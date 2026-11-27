from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, TypedDict

import networkx as nx
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph

from .attribution import compose_attributed
from .context import ContextManager
from .contracts import (
    Action,
    AnswerReview,
    Decision,
    QuestionDraft,
    ResearchBrief,
    RunRequest,
    SynthesisQuestion,
    TrajectoryAudit,
    Translation,
    utcnow,
)
from .evidence_graph import EvidenceComposition, synthesis_instructions, validate_evidence_graph
from .evidence_packet import synthesis_packet
from .evidence_plan import compile_evidence_plan
from .model import BudgetExceeded, Gateway, ModelFailure, contract_messages
from .orchestration import (
    AUDIT_INSTRUCTIONS,
    RESEARCH_INSTRUCTIONS,
    IdentityAudit,
    IdentityBrief,
    LinkedQuestion,
    contribution_report,
    identity_locator_issues,
)
from .orchestration import (
    INSTRUCTIONS as IDENTITY_INSTRUCTIONS,
)
from .plan_recovery import recover_plan
from .sources.base import SourceError
from .sources.registry import Registry
from .store import Store, canonical, digest
from .strategies import (
    STRATEGIES,
    InvestigationBrief,
    InvestigationDecision,
    StrategyAudit,
    StrategyQuestion,
    assess_strategy,
    extend_brief,
    next_need,
    source_evidence_inventory,
)
from .strategies import catalog as strategy_catalog
from .strategies import instructions as strategy_instructions
from .synthesis import (
    assess_integration,
    citation_options,
    count_integrative,
    evidence_units,
    material_identities,
    resolve_citations,
)
from .training_handoff import assess_handoff, qualifications, trajectory_lineage
from .validation import assess, plan_graph, private_locator_issues, reference_ids

PROMPTS = Path(__file__).parent / "prompts"


def prompt(name: str) -> str:
    return (PROMPTS / (name + ".md")).read_text(encoding="utf-8")


class State(TypedDict):
    run_id: str


class Engine:
    def __init__(self, store: Store, gateway: Gateway, registry: Registry, owner: str):
        self.store, self.gateway, self.registry, self.owner = store, gateway, registry, owner
        self.context = ContextManager(store, gateway, owner)

    def write(self, run_id: str, **values: Any) -> None:
        self.store.worker_update(run_id, self.owner, **values)

    def cursor(self, run_id: str) -> dict[str, Any]:
        return self.store.run(run_id)["cursor"]

    def change(self, run_id: str, phase: str, **updates: Any) -> None:
        cursor = self.cursor(run_id)
        cursor.update(updates)
        self.write(run_id, phase=phase, cursor=cursor)

    def request(self, run_id: str) -> RunRequest:
        return RunRequest.model_validate(self.store.run(run_id)["request"])

    def session(self, run_id: str) -> str:
        return run_id + ":research"

    def replay_session(self, run_id: str) -> str:
        cursor = self.cursor(run_id)
        return f"{self.candidate_session(run_id)}:replay{cursor.get('variant', 0)}"

    def candidate_session(self, run_id: str) -> str:
        cursor = self.cursor(run_id)
        base = f"{run_id}:candidate{cursor.get('candidate', 0)}"
        return base + (f":repair{cursor['composition_revision']}" if cursor.get("composition_revision") else "")

    def catalog(self, run_id: str) -> list[dict[str, Any]]:
        cursor = self.cursor(run_id)
        if cursor.get("registry_ref"):
            return self.store.get(cursor["registry_ref"])
        return self.registry.candidates(self.request(run_id).source_ids)

    def target_progress(self, run_id: str) -> int:
        request = self.request(run_id)
        if request.target_basis == "usable":
            return sum(row["collection"] in {"core", "incidental"} for row in self.store.samples(run_id))
        rows = self.store.samples(run_id, "core")
        return count_integrative(self.store, rows) if request.research_mode == "integrative" else len(rows)

    def strategy(self, run_id: str) -> str | None:
        mode = self.request(run_id).orchestration_mode
        if mode in STRATEGIES:
            return mode
        if mode == "auto":
            ref = self.cursor(run_id).get("research_brief_ref")
            return self.store.get(ref)["strategy_id"] if ref else "auto"
        return None

    async def prepare_agenda(self, run_id: str) -> dict[str, Any]:
        cursor = self.cursor(run_id)
        if not cursor.get("research_brief_ref"):
            messages = [
                {"role": "system", "content": prompt("design")},
                {
                    "role": "user",
                    "content": canonical(
                        {
                            "research_scope": self.request(run_id).research_scope,
                            "discovery_seeds": self.request(run_id).discovery_seeds,
                            "time_range": self.request(run_id).time_range,
                            "available_sources": self.catalog(run_id),
                            "previous_candidate_feedback": cursor.get("candidate_feedback"),
                            "existing_questions": [row["question"] for row in self.store.samples(run_id)],
                            "instruction": "Design the next bounded investigation. Use explicit missing evidence and actual aspect coverage in feedback to change the research direction. Do not repeat unsupported comparisons. A joint synthesis is not a separate third evidence aspect.",
                        }
                    ),
                },
            ]
            strategy = self.strategy(run_id)
            if strategy:
                options = strategy_catalog(self.catalog(run_id))
                if strategy != "auto" and not any(o["strategy_id"] == strategy and o["available"] for o in options):
                    raise ModelFailure("Selected strategy requires unavailable graph capabilities")
                messages[0]["content"] = prompt("strategy_design") + "\n" + strategy_instructions(strategy, "design")
                messages.append({"role": "user", "content": canonical({"requested_strategy": strategy, "available_strategies": [o for o in options if o["available"]]})})
            linked = self.request(run_id).orchestration_mode == "identity_evidence"
            if linked:
                messages[0]["content"] += "\n" + IDENTITY_INSTRUCTIONS
            brief = await self.gateway.ask(
                run_id,
                self.session(run_id),
                "research_design",
                str(cursor.get("candidate", 0)),
                InvestigationBrief if strategy else IdentityBrief if linked else ResearchBrief,
                messages,
            )
            if strategy:
                if strategy != "auto" and brief.strategy_id != strategy:
                    raise ModelFailure("Research agenda changed the explicitly selected strategy")
                if not any(o["strategy_id"] == brief.strategy_id and o["available"] for o in options):
                    raise ModelFailure("Research agenda selected an unavailable strategy")
            self.change(
                run_id,
                "research",
                research_brief_ref=self.store.put(brief.model_dump()),
                aspect_index=next_need(brief.model_dump(), []) if strategy else 0,
                aspect_decisions=0,
                aspect_findings=[],
                aspect_start=len(self.store.steps(run_id, self.session(run_id))),
            )
            self.store.event(run_id, "research.agenda", brief.model_dump())
        return self.store.get(self.cursor(run_id)["research_brief_ref"])

    def finish_aspect(self, run_id: str, decision: Decision) -> None:
        cursor = self.cursor(run_id)
        brief = self.store.get(cursor["research_brief_ref"])
        aspect = brief["aspects"][cursor["aspect_index"]]
        history = self.store.steps(run_id, self.session(run_id))
        observed = {s["local_id"]: s for s in history}
        valid = [sid for sid in decision.evidence_step_ids if sid in observed and evidence_units(observed[sid])]
        if len(valid) != len(set(decision.evidence_step_ids)):
            self.feedback(
                run_id, "An aspect finding must cite actual content-bearing steps, not missing IDs or search metadata."
            )
            return
        finding = {
            **aspect,
            "evidence_step_ids": list(dict.fromkeys(valid)),
            "finding": decision.note,
            "status": "evidence_collected" if valid else "gap",
        }
        findings = [*cursor.get("aspect_findings", []), finding]
        next_index = next_need(brief, findings) if self.strategy(run_id) else cursor["aspect_index"] + 1
        self.change(
            run_id,
            "compose" if next_index == len(brief["aspects"]) and not self.strategy(run_id) else "research",
            aspect_index=next_index,
            aspect_decisions=0,
            aspect_findings=findings,
            plan_stalls=0,
            aspect_start=len(history),
        )
        self.store.event(run_id, "research.aspect_completed", finding)
        self.store.add_message(run_id, self.session(run_id), "user", canonical({"aspect_findings": findings}))

    def source_gap_repair_needed(self, run_id: str) -> bool:
        cursor = self.cursor(run_id)
        if cursor.get("agenda_revised") or len(self.catalog(run_id)) < 2:
            return False
        selected = {sid for f in cursor.get("aspect_findings", []) for sid in f.get("evidence_step_ids", [])}
        actual = [s for s in self.store.steps(run_id, self.session(run_id)) if s["local_id"] in selected]
        sources = source_evidence_inventory(actual, cursor.get("aspect_findings", []))["contributing_sources"]
        return len(sources) == 1

    async def repair_source_gap(self, run_id: str, agenda: dict) -> None:
        cursor = self.cursor(run_id)
        findings = cursor.get("aspect_findings", [])
        selected = {sid for f in findings for sid in f.get("evidence_step_ids", [])}
        steps = [s for s in self.store.steps(run_id, self.session(run_id)) if s["local_id"] in selected]
        packet_budget = self.gateway.config.input_capacity
        packet = synthesis_packet(self.request(run_id).research_scope, findings, steps, packet_budget)
        messages = [
            {"role": "system", "content": "The investigation has real findings but only one contributing source. You have ONE chance to add a genuinely complementary information need using another available source. Read the actual findings and catalog: choose a genomic property, recorded relationship, applicability condition or other relevant information that changes ONE coherent comparison/selection/explanation. Do not add identity trivia, repeat a paper via a mirror, demand unavailable entity types, or force FDA for non-regulatory questions. Return kind=complete_aspect, note explaining feasibility, and additional_needs with at most ONE new need (unique aspect_id, entities, depends_on referencing existing needs, candidate_sources/capabilities, evidence_role). No tool actions in this decision. If no suitable complement is feasible, additional_needs=[] and explain the gap. Actual querying follows through the normal research agent."},
            {"role": "user", "content": canonical({"agenda": agenda, "evidence_packet": packet, "available_sources": self.catalog(run_id)})},
        ]
        while (await self.gateway.count(contract_messages(InvestigationDecision, messages)))[0] > self.gateway.config.input_capacity:
            packet_budget //= 2
            packet = synthesis_packet(self.request(run_id).research_scope, findings, steps, packet_budget)
            if packet_budget < 256 or not packet["actual_aspect_evidence"]:
                self.store.event(run_id, "research.source_gap_skipped", {"reason": "Full revision contract and evidence exceed working context budget"})
                self.change(run_id, "compose", agenda_revised=True)
                return
            messages[1]["content"] = canonical({"agenda": agenda, "evidence_packet": packet, "available_sources": self.catalog(run_id)})
        decision = await self.gateway.ask(run_id, self.session(run_id), "research_gap", str(cursor.get("candidate", 0)), InvestigationDecision, messages)
        if len(decision.additional_needs) > 1:
            self.feedback(run_id, "Source-gap revision proposed more than one need; retaining the original investigation.")
            self.change(run_id, "compose", agenda_revised=True)
            return
        try:
            revised = extend_brief(agenda, decision.additional_needs)
        except ValueError as exc:
            self.feedback(run_id, "Source-gap revision was invalid: " + str(exc))
            self.change(run_id, "compose", agenda_revised=True)
            return
        self.store.event(run_id, "research.source_gap_revision", decision.model_dump())
        self.change(run_id, "research" if decision.additional_needs else "compose", agenda_revised=True,
                    research_brief_ref=self.store.put(revised), aspect_index=next_need(revised, findings),
                    aspect_decisions=0, plan_stalls=0, aspect_start=len(self.store.steps(run_id, self.session(run_id))))

    async def route(self, state: State) -> str:
        run_id = state["run_id"]
        run = self.store.run(run_id)
        if run["lease_owner"] != self.owner or run["status"] not in {"running", "pausing"}:
            return END
        if run["pause_requested"]:
            self.write(run_id, status="paused")
            return END
        return run["phase"]

    async def process(self, run_id: str) -> None:
        graph = StateGraph(State)
        nodes = {
            "research": self.research,
            "execute": self.execute,
            "compose": self.compose,
            "replay": self.replay,
            "audit": self.audit,
            "review": self.review,
            "translate": self.translate,
            "next": self.next_candidate,
        }
        graph.add_conditional_edges(START, self.route, {**{k: k for k in nodes}, END: END})
        for name, function in nodes.items():

            async def node(state: State, task=function) -> State:
                start = time.monotonic()
                current = self.store.run(state["run_id"])
                if current["lease_owner"] != self.owner or current["pause_requested"]:
                    return state
                try:
                    await task(state["run_id"])
                finally:
                    current = self.store.run(state["run_id"])
                    if current["lease_owner"] == self.owner and current["status"] in {"running", "pausing"}:
                        stats = current["stats"]
                        stats["active_seconds"] = round(stats.get("active_seconds", 0) + time.monotonic() - start, 3)
                        stats.update(self.store.usage(state["run_id"]))
                        self.write(state["run_id"], stats=stats)
                return state

            graph.add_node(name, node)
            graph.add_conditional_edges(name, self.route, {**{k: k for k in nodes}, END: END})
        async with AsyncPostgresSaver.from_conn_string(self.store.checkpoint_conninfo) as saver:
            # Concurrent workers may initialize the same checkpoint schema.
            # A session lock also coordinates separate server processes.
            # A blocking lock SELECT holds a transaction snapshot that concurrent
            # index creation can wait for, deadlocking the migration owner.
            while True:
                lock = await saver.conn.execute("SELECT pg_try_advisory_lock(hashtextextended(current_schema(),0)) AS acquired")
                if (await lock.fetchone())["acquired"]:
                    break
                await asyncio.sleep(0.1)
            try:
                await saver.setup()
            finally:
                await saver.conn.execute("SELECT pg_advisory_unlock(hashtextextended(current_schema(),0))")
            compiled = graph.compile(checkpointer=saver)
            await compiled.ainvoke(
                {"run_id": run_id}, {"configurable": {"thread_id": run_id}, "recursion_limit": 200000}
            )

    async def research(self, run_id: str) -> None:
        request, cursor = self.request(run_id), self.cursor(run_id)
        if cursor.get("active_branch"):
            await self.delegate(run_id, cursor["active_branch"]["subtask"])
            return
        if not cursor.get("registry_ref"):
            catalog = self.registry.candidates(request.source_ids)
            if not catalog:
                raise SourceError("No configured source is available", "unavailable")
            key = self.store.put(catalog)
            self.change(run_id, "research", registry_ref=key, candidate=0, research_iteration=0)
            self.store.event(
                run_id, "registry.snapshot", {"registry_ref": key, "source_ids": [s["source_id"] for s in catalog]}
            )
            cursor = self.cursor(run_id)
        if cursor.get("candidate", 0) >= request.budget.max_candidates:
            attempted = cursor["candidate"]
            completed = self.target_progress(run_id)
            self.write(
                run_id,
                status="completed_with_gaps",
                error=(
                    f"候选问题尝试上限已用尽（{attempted}/{request.budget.max_candidates} 次，"
                    f"max_candidates）；目标题目 {completed}/{request.target_count} 道。"
                    "可在任务详情的「调整恢复预算」中提高「候选数」后恢复。"
                ),
            )
            return
        agenda = None
        if request.research_mode == "integrative":
            agenda = await self.prepare_agenda(run_id)
            cursor = self.cursor(run_id)
            if cursor["aspect_index"] >= len(agenda["aspects"]):
                if self.strategy(run_id) and self.source_gap_repair_needed(run_id):
                    await self.repair_source_gap(run_id, agenda)
                    return
                self.change(run_id, "compose")
                return
            if cursor.get("aspect_decisions", 0) >= 6:
                recent = self.store.steps(run_id, self.session(run_id))[cursor.get("aspect_start", 0) :]
                self.finish_aspect(
                    run_id,
                    Decision(
                        kind="complete_aspect",
                        note="Bounded aspect exploration reached six decisions; retained actual content for synthesis.",
                        evidence_step_ids=[s["local_id"] for s in recent if evidence_units(s)],
                    ),
                )
                return
        strategy = self.strategy(run_id)
        system = prompt("research")
        if strategy:
            system += "\n" + strategy_instructions(strategy, "research")
        if request.orchestration_mode == "identity_evidence":
            system += "\n" + RESEARCH_INSTRUCTIONS
        messages = await self.context.prepare(run_id, self.session(run_id), system, self.catalog(run_id))
        messages.append(
            {
                "role": "user",
                "content": canonical(
                    {
                        "delegation_enabled": request.allow_delegation,
                        "existing_questions": [row["question"] for row in self.store.samples(run_id)][:15],
                        "progress": {
                            "accepted_core": len(self.store.samples(run_id, "core")),
                            "target_samples": request.target_count,
                            "accepted_target": self.target_progress(run_id),
                            "target_basis": request.target_basis,
                            "research_mode": request.research_mode,
                            "notice": "Evidence-sufficient replayed core or incidental samples meet the target; auxiliary and duplicate questions do not." if request.target_basis == "usable" else "In integrative mode ONLY eligible integrative samples meet the target. Ordinary core, auxiliary and duplicate questions do not.",
                        },
                        "research_agenda": agenda,
                        "discovery_seeds": request.discovery_seeds,
                        "current_aspect": agenda["aspects"][cursor["aspect_index"]] if agenda else None,
                        "aspect_findings": cursor.get("aspect_findings", []),
                        **({"source_evidence_inventory": source_evidence_inventory(
                            self.store.steps(run_id, self.session(run_id)), cursor.get("aspect_findings", [])
                        )} if strategy else {}),
                    }
                ),
            }
        )
        iteration = cursor.get("research_iteration", 0)
        if strategy and (await self.gateway.count(contract_messages(InvestigationDecision, messages)))[0] > self.gateway.config.input_capacity:
            # Coverage is optional navigation metadata; never evict observations for it.
            payload = json.loads(messages[-1]["content"])
            payload.pop("source_evidence_inventory", None)
            messages[-1]["content"] = canonical(payload)
        decision = await self.gateway.ask(run_id, self.session(run_id), "research", str(iteration), InvestigationDecision if strategy else Decision, messages)
        self.store.add_message(run_id, self.session(run_id), "assistant", decision.model_dump_json())
        self.change(
            run_id, "research", research_iteration=iteration + 1, aspect_decisions=cursor.get("aspect_decisions", 0) + 1
        )
        self.store.event(run_id, "agent.decision", decision.model_dump(), self.session(run_id))
        if strategy and decision.additional_needs:
            if cursor.get("agenda_revised"):
                self.feedback(run_id, "Agenda revision already used; finish the current needs within budget.")
                return
            try:
                agenda = extend_brief(agenda, decision.additional_needs)
            except ValueError as exc:
                self.feedback(run_id, "Invalid information need update: " + str(exc))
                return
            self.change(run_id, "research", research_brief_ref=self.store.put(agenda), agenda_revised=True)
            self.store.event(run_id, "research.agenda_revised", agenda)
        if agenda and decision.kind in {"compose", "stop", "complete_aspect"}:
            self.finish_aspect(run_id, decision)
            return
        if decision.kind == "plan":
            history = self.store.steps(run_id, self.session(run_id))
            if strategy:
                try:
                    recovered = recover_plan(decision.actions, history, iteration)
                except ValueError as exc:
                    self.plan_stalled(run_id, str(exc))
                    return
                if recovered.reused or recovered.renamed:
                    self.store.event(run_id, "research.plan_recovered", {
                        "reused": recovered.reused, "renamed": recovered.renamed,
                        "new_steps": [a.step_id for a in recovered.actions],
                    })
                    self.feedback(run_id, "Existing observations were reused; ID mapping: " + canonical(recovered.reused)
                                  + ". Changed actions have fresh IDs: " + canonical(recovered.renamed)
                                  + ". Cite existing evidence in complete_aspect or retrieve genuinely missing information.")
                decision = decision.model_copy(update={"actions": recovered.actions})
                if not decision.actions:
                    self.plan_stalled(run_id, "No new action remains after reusing exact previous calls. Complete the current need or change the query.")
                    return
            if request.orchestration_mode == "identity_evidence":
                issues = identity_locator_issues(decision.actions, self.store.steps(run_id, self.session(run_id)), request.research_scope)
                if issues:
                    self.feedback(run_id, "\n".join(issues))
                    return
            earlier = {s["local_id"] for s in self.store.steps(run_id, self.session(run_id))}
            newly = {a.step_id for a in decision.actions}
            if not decision.actions or earlier & newly:
                message = "A plan needs new unique step IDs; prior steps are already recorded."
                if request.orchestration_mode == "identity_evidence" or strategy:
                    message += " Existing IDs: " + ", ".join(sorted(earlier)) + ". Reuse their observations by citing evidence_step_ids in complete_aspect when they answer current_aspect. Only propose NEW actions for missing information, with fresh IDs. Do not restart the whole agenda."
                self.feedback(run_id, message)
                return
            graph = nx.DiGraph()
            graph.add_nodes_from(newly)
            for action in decision.actions:
                deps = set(action.depends_on) | reference_ids(action.semantic_args)
                if action.condition:
                    deps.add(action.condition.from_step)
                if not deps <= (earlier | newly):
                    handler = self.plan_stalled if strategy else self.feedback
                    handler(run_id, "A query references an observation not yet available. Use public inputs or prior results.")
                    return
                graph.add_edges_from((p, action.step_id) for p in deps if p in newly)
            if not nx.is_directed_acyclic_graph(graph):
                handler = self.plan_stalled if strategy else self.feedback
                handler(run_id, "Proposed plan is cyclic; produce an acyclic partial plan.")
                return
            by_id = {a.step_id: a.model_dump() for a in decision.actions}
            plan = [by_id[i] for i in nx.topological_sort(graph)]
            self.change(run_id, "execute", pending_plan_ref=self.store.put(plan), pending_index=0)
        elif decision.kind == "compose":
            if not any(s["status"] == "succeeded" for s in self.store.steps(run_id, self.session(run_id))):
                self.feedback(run_id, "No actual evidence has been observed. Retrieve before composing a question.")
            else:
                self.change(run_id, "compose")
        elif decision.kind == "delegate":
            if not request.allow_delegation or not decision.subtask.strip():
                self.feedback(run_id, "Delegation is disabled or has no explicit subtask; continue your own research.")
            else:
                await self.delegate(run_id, decision.subtask)
        else:
            observed = len(self.store.steps(run_id, self.session(run_id)))
            if observed > cursor.get("last_composed_step_count", 0):
                self.store.event(run_id, "agent.research_finished", {"note": decision.note, "next": "compose"})
                self.change(run_id, "compose")
                return
            self.store.event(run_id, "agent.stopped", {"reason": decision.note})
            self.write(
                run_id, status="completed_with_gaps", error=decision.note or "Research ended before requested target"
            )

    def feedback(self, run_id: str, message: str) -> None:
        self.store.add_message(run_id, self.session(run_id), "user", message)
        self.store.event(run_id, "agent.feedback", {"message": message})

    def plan_stalled(self, run_id: str, reason: str) -> None:
        cursor = self.cursor(run_id)
        stalled = cursor.get("plan_stalls", 0) + 1
        self.change(run_id, "research", plan_stalls=stalled)
        self.store.event(run_id, "research.no_progress", {"attempts": stalled, "reason": reason})
        if stalled <= 2:
            self.feedback(run_id, reason)
            return
        # Preserve the failed investigation; do not promote reused metadata to evidence.
        if cursor.get("research_brief_ref"):
            self.finish_aspect(run_id, Decision(kind="complete_aspect", note="Unresolved after bounded plan recovery: " + reason))
        else:
            self.write(run_id, status="completed_with_gaps", error=reason)

    async def execute(self, run_id: str) -> None:
        cursor = self.cursor(run_id)
        plan = self.store.get(cursor["pending_plan_ref"])
        index = cursor["pending_index"]
        if index >= len(plan):
            self.change(run_id, "research")
            return
        action = Action.model_validate(plan[index])
        self.gateway.check_budget(run_id, next_tool=not action.capability_id.startswith("context."))
        steps = self.store.steps(run_id, self.session(run_id))
        results = {s["local_id"]: s["observation"] for s in steps if s["status"] in {"succeeded", "empty"}}
        step = await self.registry.execute(
            action, run_id, self.session(run_id), "construction", results, self.request(run_id).source_ids
        )
        self.store.add_message(
            run_id,
            self.session(run_id),
            "user",
            canonical(
                {
                    "step_id": action.step_id,
                    "source_id": step["source_id"],
                    "status": step["status"],
                    "actual_observation": step["observation"],
                    "view_limited": step.get("view_limited", False),
                }
            ),
        )
        progress = {"plan_stalls": 0} if step["status"] in {"succeeded", "empty"} and not action.capability_id.startswith("context.") else {}
        self.change(run_id, "execute" if index + 1 < len(plan) else "research", pending_index=index + 1, **progress)

    async def compose(self, run_id: str) -> None:
        cursor = self.cursor(run_id)
        integrated = bool(cursor.get("research_brief_ref"))
        dependency_first = integrated and self.request(run_id).composition_mode == "dependency_first"
        structured = integrated and self.request(run_id).composition_mode == "evidence_graph"
        attributed = integrated and self.request(run_id).composition_mode == "attribution_first"
        schema = EvidenceComposition if structured else SynthesisQuestion if integrated else QuestionDraft
        strategy = self.strategy(run_id)
        if strategy:
            schema = StrategyQuestion
        if self.request(run_id).orchestration_mode == "identity_evidence":
            schema = LinkedQuestion
        if cursor.get("research_brief_ref"):
            findings = cursor.get("aspect_findings", [])
            steps = list({s["local_id"]: s for s in self.store.steps(run_id, self.session(run_id))}.values())
            packet_budget = self.gateway.config.input_capacity * 2
            packet = synthesis_packet(self.request(run_id).research_scope, findings, steps, packet_budget)
            messages = [
                {
                    "role": "system",
                    "content": prompt("strategy_synthesize") if strategy else synthesis_instructions(
                        "direct" if attributed or dependency_first else self.request(run_id).composition_mode
                    ),
                },
                {"role": "user", "content": canonical(packet)},
            ]
        else:
            messages = await self.context.prepare(run_id, self.session(run_id), prompt("compose"), self.catalog(run_id))
        messages.append(
            {
                "role": "user",
                "content": (
                    "Produce one evidence-grounded question, comprehensive when supported. Select evidence_steps only from actual_aspect_evidence; do not create a plan. Existing questions:\n"
                    if cursor.get("research_brief_ref")
                    else "Produce one new evidence-compositional research question. You may propose at most one shorter alternative plan using available capabilities. Requirements' evidence_steps refer to the reference_plan IDs. Existing questions:\n"
                )
                + canonical([r["question"] for r in self.store.samples(run_id)]),
            }
        )
        if self.request(run_id).orchestration_mode == "identity_evidence":
            messages.append({"role": "user", "content": IDENTITY_INSTRUCTIONS + "\nInformation needs (not evidence):\n" + canonical(self.store.get(cursor["research_brief_ref"]))})
        if strategy:
            messages.append({"role": "user", "content": strategy_instructions(strategy, "compose")})
            if cursor.get("composition_feedback"):
                messages.append({"role": "user", "content": "Revise the previous candidate ONCE using the same actual evidence packet. Keep discovered answers out of public premises, remove unasked obligations and narrow unsupported requests. Preserve the research objective and complementary information; do not invent new results. Previous candidate and specific defects: " + canonical(cursor["composition_feedback"])})
            # The packet already labels source and step IDs. Avoid duplicating a
            # whole-session inventory at the expense of the original evidence.
        if cursor.get("research_brief_ref"):
            while (await self.gateway.count(contract_messages(schema, messages)))[0] > self.gateway.config.input_capacity:
                packet_budget //= 2
                packet = synthesis_packet(self.request(run_id).research_scope, findings, steps, packet_budget)
                messages[1]["content"] = canonical(packet)
                if not packet["actual_aspect_evidence"]:
                    break
            visible_evidence = {item["step_id"] for item in packet["actual_aspect_evidence"]}
            self.store.event(run_id, "compose.evidence_packaged", packet["coverage"])
            if not visible_evidence:
                if not packet["coverage"]["cited_step_count"]:
                    reason = "No content-bearing discovery was supplied by research"
                elif not packet["coverage"]["omitted_step_ids"]:
                    reason = "Cited steps contain no successful content-bearing discovery"
                else:
                    reason = "No visible content-bearing discovery fits the composition input budget"
                self.feedback(run_id, reason)
                self.change(
                    run_id, "next", rejected_reason=reason, candidate_feedback={"rejected": True, "reason": reason}
                )
                return
        session = self.candidate_session(run_id)
        if dependency_first:
            from .dependency_composition import compose_dependency

            try:
                response, dependency = await compose_dependency(
                    self.gateway,
                    run_id,
                    session,
                    self.request(run_id).research_scope,
                    [s for s in steps if s["local_id"] in visible_evidence],
                )
            except ValueError as exc:
                reason = "Invalid dependency selection or mapping: " + str(exc)
                self.feedback(run_id, reason)
                self.change(
                    run_id, "next", rejected_reason=reason, candidate_feedback={"rejected": True, "reason": reason}
                )
                return
            self.store.artifact(run_id, "composition.dependency", dependency)
        elif attributed:
            try:
                response = await compose_attributed(
                    self.gateway,
                    run_id,
                    session,
                    self.request(run_id).research_scope,
                    [s for s in steps if s["local_id"] in visible_evidence],
                    [r["question"] for r in self.store.samples(run_id)],
                )
            except ValueError as exc:
                reason = "Invalid attribution selection or mapping: " + str(exc)
                self.feedback(run_id, reason)
                self.change(
                    run_id, "next", rejected_reason=reason, candidate_feedback={"rejected": True, "reason": reason}
                )
                return
        else:
            response = await self.gateway.ask(run_id, session, "compose", "draft", schema, messages)
        proposed = response.draft if structured else response
        if integrated:
            selected = {sid for requirement in proposed.requirements for sid in requirement.evidence_steps}
            identities = material_identities(steps)
            materials = {
                unit["id"]
                for step in steps
                if step["local_id"] in selected
                for unit in evidence_units(step, identities)
            }
            if not strategy and not attributed and not dependency_first and len(materials) < 2 and len(proposed.aspects) >= 2:
                response = await self.gateway.ask(
                    run_id,
                    session,
                    "compose",
                    "evidence_selection_repair",
                    schema,
                    [
                        *messages,
                        {"role": "assistant", "content": response.model_dump_json()},
                        {
                            "role": "user",
                            "content": f"Your selected evidence contains only {len(materials)} distinct material records. Recompose once around complementary information from at least two observed materials. Change the information needs if necessary; do not merely add unused steps or relabel one paper as several aspects. Use only the actual evidence packet. If the packet genuinely cannot sustain this, preserve an honest simpler question rather than inventing facts.",
                        },
                    ],
                )
                proposed = response.draft if structured else response
        try:
            if structured:
                report = validate_evidence_graph(response, [s for s in steps if s["local_id"] in visible_evidence])
                graph_payload = {**response.model_dump(), "validation": report}
                artifact_id = self.store.artifact(run_id, "composition.evidence_graph", graph_payload)
                self.store.event(
                    run_id,
                    "composition.evidence_graph",
                    {"artifact_id": artifact_id, "content_ref": self.store.put(graph_payload), **report},
                )
                if not report["structurally_valid"]:
                    raise ValueError("Invalid evidence graph: " + "; ".join(report["errors"]))
            if integrated:
                hidden = {sid for req in proposed.requirements for sid in req.evidence_steps} - visible_evidence
                if hidden:
                    raise ValueError(
                        "Every selected step must be a visible content-bearing discovery; unavailable steps: "
                        + ", ".join(sorted(hidden))
                    )
            if strategy:
                self.change(run_id, "compose", blueprint_ref=self.store.put(proposed.blueprint.model_dump()))
                proposed = SynthesisQuestion.model_validate(proposed.model_dump(exclude={"blueprint"}))
            draft = compile_evidence_plan(proposed, steps) if integrated else proposed
        except ValueError as exc:
            self.store.artifact(run_id, "draft.invalid_evidence", {"draft": proposed.model_dump(), "error": str(exc)})
            self.feedback(run_id, "Evidence selection could not be compiled: " + str(exc))
            self.change(
                run_id,
                "next",
                rejected_reason=str(exc),
                candidate_feedback={"question": proposed.question, "rejected": True, "reason": str(exc)},
            )
            return

        def plan_errors(value: QuestionDraft) -> list[str]:
            try:
                plan_graph(value.reference_plan)
                errors = private_locator_issues(value)
                for alternative in value.alternative_plans:
                    plan_graph(alternative)
                    errors.extend(private_locator_issues(value.model_copy(update={"reference_plan": alternative})))
                return errors
            except ValueError as exc:
                return [str(exc)]

        errors = plan_errors(draft)
        if errors and not integrated:
            draft = await self.gateway.ask(
                run_id,
                session,
                "compose",
                "plan_repair",
                QuestionDraft,
                [
                    *messages,
                    {"role": "assistant", "content": draft.model_dump_json()},
                    {
                        "role": "user",
                        "content": "Repair only the executable plan and evidence-step references, once. Preserve the question if possible. Use concept searches based on public question, then nested JSON from_step/path references; do not add private IDs to public_context. Errors: "
                        + canonical(errors),
                    },
                ],
            )
        try:
            plan_graph(draft.reference_plan)
            issues = private_locator_issues(draft)
            if issues:
                raise ValueError("; ".join(issues))
            for alternative in draft.alternative_plans:
                plan_graph(alternative)
                issues = private_locator_issues(draft.model_copy(update={"reference_plan": alternative}))
                if issues:
                    raise ValueError("Alternative plan: " + "; ".join(issues))
        except ValueError as exc:
            self.store.artifact(run_id, "draft.invalid_plan", {"draft": draft.model_dump(), "error": str(exc)})
            self.feedback(run_id, "Question candidate had an invalid plan: " + str(exc))
            self.change(
                run_id,
                "next",
                rejected_reason=str(exc),
                candidate_feedback={"question": draft.question, "rejected": True, "reason": str(exc)},
            )
            return
        self.change(
            run_id,
            "replay",
            draft_ref=self.store.put(draft.model_dump()),
            variant=0,
            replay_index=0,
            variant_refs=[],
            review_ref=None,
            sample_id=None,
            last_composed_step_count=len(self.store.steps(run_id, self.session(run_id))),
        )
        self.store.event(
            run_id,
            "question.drafted",
            {
                "question": draft.question,
                "task_type": draft.task_type,
                "reference_steps": len(draft.reference_plan),
                "draft_ref": self.cursor(run_id)["draft_ref"],
            },
            "compose",
        )

    def draft(self, run_id: str) -> QuestionDraft:
        return QuestionDraft.model_validate(self.store.get(self.cursor(run_id)["draft_ref"]))

    def active_draft(self, run_id: str) -> QuestionDraft:
        draft = self.draft(run_id)
        variant = self.cursor(run_id).get("variant", 0)
        return (
            draft if variant == 0 else draft.model_copy(update={"reference_plan": draft.alternative_plans[variant - 1]})
        )

    async def replay(self, run_id: str) -> None:
        draft, cursor = self.active_draft(run_id), self.cursor(run_id)
        graph = plan_graph(draft.reference_plan)
        ids = list(nx.topological_sort(graph))
        index = cursor.get("replay_index", 0)
        if index >= len(ids):
            self.change(run_id, "audit")
            return
        actions = {a.step_id: a for a in draft.reference_plan}
        action = actions[ids[index]]
        self.gateway.check_budget(run_id, next_tool=not action.capability_id.startswith("context."))
        session = self.replay_session(run_id)
        earlier = self.store.steps(run_id, session)
        results = {s["local_id"]: s["observation"] for s in earlier if s["status"] in {"succeeded", "empty"}}
        self.store.artifact(
            run_id,
            "public_replay_state",
            {
                "question": draft.question,
                "public_context": draft.public_context,
                "session_id": session,
                "before_step": action.step_id,
                "visible_step_ids": list(results),
                "catalog_ref": cursor["registry_ref"],
                "input_view_kind": "public_replay_state",
            },
        )
        await self.registry.execute(
            action, run_id, session, "reference_replay", results, self.request(run_id).source_ids
        )
        self.change(run_id, "replay" if index + 1 < len(ids) else "audit", replay_index=index + 1)

    async def audit(self, run_id: str) -> None:
        draft, cursor = self.active_draft(run_id), self.cursor(run_id)
        steps = list({s["local_id"]: s for s in self.store.steps(run_id, self.replay_session(run_id))}.values())
        quotes = citation_options(steps)
        linked = self.request(run_id).orchestration_mode == "identity_evidence"
        strategy = self.strategy(run_id)
        messages = [
            {"role": "system", "content": prompt("audit") + ("\n" + strategy_instructions(strategy, "audit") if strategy else "\n" + AUDIT_INSTRUCTIONS if linked else "")},
            {
                "role": "user",
                "content": canonical(
                    {
                        "question": draft.question,
                        "public_context": draft.public_context,
                        "requirements": [r.model_dump() for r in draft.requirements],
                        "aspects": [a.model_dump() for a in draft.aspects],
                        "integration_goal": draft.integration_goal,
                        "blueprint": self.store.get(cursor["blueprint_ref"]) if strategy and cursor.get("blueprint_ref") else None,
                        "citation_options": quotes,
                        "actual_steps": [
                            {
                                "step_id": s["local_id"],
                                "action": s["action"],
                                "capability_id": s["capability_id"],
                                "args_template": s["args_template"],
                                "args_resolved": s.get("args_resolved"),
                                "status": s["status"],
                                "observation": s["observation"],
                            }
                            for s in steps
                        ],
                    }
                ),
            },
        ]
        audit = await self.gateway.ask(
            run_id,
            self.replay_session(run_id),
            "trajectory_audit",
            "audit",
            StrategyAudit if strategy else IdentityAudit if linked else TrajectoryAudit,
            messages,
            output_tokens=5000,
        )
        audit = resolve_citations(audit, quotes)
        validation = assess(draft, steps, audit)
        validation["integration"] = assess_integration(draft, steps, audit, validation, minimum_aspects=2)
        if self.request(run_id).orchestration_mode == "identity_evidence":
            report = contribution_report(self.store.get(cursor["research_brief_ref"]), draft, steps, validation)
            validation["orchestration"] = report
            validation["integration"]["eligible"] = report["eligible"]
            validation["integration"]["issues"].extend(report["issues"])
        if strategy:
            validation["handoff"] = assess_handoff(self.store.get(cursor["blueprint_ref"]), validation, draft.question, draft.public_context)
            report = assess_strategy(self.store.get(cursor["research_brief_ref"]), steps, validation)
            report["evidence_integration_eligible"] = report["eligible"]
            report["eligible"] = bool(report["eligible"] and validation["handoff"]["eligible"])
            report["issues"].extend(validation["handoff"]["issues"])
            validation["orchestration"] = report
            validation["integration"]["eligible"] = report["eligible"]
            validation["integration"]["issues"].extend(report["issues"])
        variant_payload = {
            "variant": cursor.get("variant", 0),
            "plan": [a.model_dump() for a in draft.reference_plan],
            "steps": steps,
            "validation": validation,
        }
        key = self.store.put(variant_payload)
        refs = list(cursor.get("variant_refs", []))
        if key not in refs:
            refs.append(key)
        self.store.event(
            run_id,
            "trajectory.audited",
            {
                "variant": cursor.get("variant", 0),
                "planning_eligible": validation["planning_eligible"],
                "meaningful_actions": validation["meaningful_actions"],
                "validation_ref": self.store.put(validation),
            },
            "validation",
        )
        current_variant = cursor.get("variant", 0)
        remaining_calls = self.request(run_id).budget.max_model_calls - self.store.usage(run_id)["model_calls"]
        handoff = validation.get("handoff", {})
        if strategy and not cursor.get("composition_revision") and remaining_calls >= 3 and handoff.get("status") == "assessed" and not handoff.get("eligible"):
            artifact = self.store.artifact(run_id, "candidate.before_repair", {"draft": draft.model_dump(), "blueprint": self.store.get(cursor["blueprint_ref"]), "variant": variant_payload})
            self.store.event(run_id, "composition.repair_requested", {"artifact_id": artifact, "issues": handoff["issues"]})
            self.change(run_id, "compose", composition_revision=1, composition_original_artifact=artifact,
                        composition_feedback={"question": draft.question, "issues": handoff["issues"]})
            return
        if current_variant < len(self.draft(run_id).alternative_plans) and remaining_calls >= 4:
            self.change(run_id, "replay", variant=current_variant + 1, replay_index=0, variant_refs=refs)
        else:
            self.change(run_id, "review", variant_refs=refs)

    async def review(self, run_id: str) -> None:
        cursor, draft = self.cursor(run_id), self.draft(run_id)
        stable_sample_id = "sample_" + digest({"run_id": run_id, "candidate": cursor.get("candidate", 0)})[:24]
        try:
            existing_sample = self.store.sample(stable_sample_id)
        except KeyError:
            existing_sample = None
        if existing_sample:
            self.change(
                run_id,
                "translate" if self.request(run_id).translate and not existing_sample.get("translation") else "next",
                sample_id=stable_sample_id,
            )
            return
        variants = [self.store.get(key) for key in cursor["variant_refs"]]
        eligible = [v for v in variants if v["validation"]["planning_eligible"]]
        integrated = [v for v in eligible if v["validation"].get("integration", {}).get("eligible")]
        choices = integrated or eligible
        selected = min(choices, key=lambda v: len(v["validation"]["retained_step_ids"])) if choices else variants[0]
        validation = selected["validation"]
        retained = set(validation["retained_step_ids"])
        steps = [s for s in selected["steps"] if s["id"] in validation["retained_execution_ids"]]
        if not steps:
            steps = list({s["local_id"]: s for s in selected["steps"]}.values())
        review = AnswerReview(quality="needs_review", issues=["Answer prose not reviewed"])
        if self.request(run_id).target_basis != "usable":
            try:
                review = await self.gateway.ask(
                    run_id,
                    self.candidate_session(run_id),
                    "answer_review",
                    "once",
                    AnswerReview,
                    [
                        {"role": "system", "content": prompt("review") + (
                            "\nFor FDA evidence distinguish Indications and Usage from Clinical Studies eligibility. A trial exclusion is not an explicit regulatory contraindication or proof of no benefit. Correct this locally if the question is otherwise supported."
                            if self.request(run_id).orchestration_mode == "identity_evidence" else ""
                        )},
                        {
                            "role": "user",
                            "content": canonical(
                                {
                                    "question": draft.question,
                                    "reference_answer": draft.reference_answer,
                                    "evidence": [
                                        {"step_id": s["local_id"], "observation": s["observation"]} for s in steps
                                    ],
                                }
                            ),
                        },
                    ],
                    output_tokens=2400,
                    repair=False,
                )
            except (ModelFailure, BudgetExceeded) as exc:
                self.store.event(run_id, "answer_review.not_completed", {"reason": str(exc)}, "review")
        if review.revised_answer:
            draft = draft.model_copy(update={"reference_answer": review.revised_answer})
        if not review.question_supported:
            validation["planning_eligible"] = False
            validation["sufficiency"] = False
            validation["integration"]["eligible"] = False
            validation["integration"]["issues"].append("Lightweight review found a question/evidence scope mismatch")
            if "orchestration" in validation:
                validation["orchestration"]["eligible"] = False
                validation["orchestration"]["issues"].append("Lightweight review found a question/evidence scope mismatch")
        if validation["planning_eligible"]:
            collection, status = "core", "accepted"
        elif validation["sufficiency"] and validation["parameter_visibility"] and validation["execution"]["passed"]:
            collection, status = "incidental", "non_core"
        elif (
            validation["parameter_visibility"]
            and validation["execution"]["passed"]
            and validation["support_matrix_valid"]
            and validation["audit"]["task_clear"]
        ):
            collection, status = "auxiliary", "unverified"
        else:
            self.store.artifact(
                run_id,
                "candidate.rejected",
                {"draft": draft.model_dump(), "variants": variants, "answer_review": review.model_dump()},
            )
            self.feedback(
                run_id,
                "Candidate was not usable: "
                + canonical(
                    {
                        "sufficiency": validation["sufficiency"],
                        "parameter_visibility": validation["parameter_visibility"],
                        "issues": [
                            *validation["audit"]["parameter_issues"],
                            *validation["execution"]["issues"],
                            *validation.get("locator_issues", []),
                        ],
                        "missing_requirements": [r for r in validation["audit"]["grounding"] if not r["supported"]],
                        "task_clear": validation["audit"]["task_clear"],
                    }
                ),
            )
            self.change(
                run_id,
                "next",
                rejected_reason="Parameter visibility or reference execution failed",
                candidate_feedback={
                    "question": draft.question,
                    "rejected": True,
                    "parameter_issues": validation["audit"]["parameter_issues"],
                    "execution_issues": validation["execution"]["issues"],
                    "locator_issues": validation.get("locator_issues", []),
                    "missing_information": [row for row in validation["audit"]["grounding"] if not row["supported"]],
                    "task_clear": validation["audit"]["task_clear"],
                },
            )
            return
        # Exact public task deduplication, independent of source result ordering.
        normalized_question = " ".join(draft.question.casefold().split())
        fingerprint = digest({"question": normalized_question, "context": draft.public_context})

        # Original record identities group evidence-equivalent rewrites conservatively.
        def record_ids(value):
            if isinstance(value, dict):
                return {
                    str(v)
                    for k, v in value.items()
                    if k in {"record_id", "pmid", "pmcid", "doi", "url"} and isinstance(v, (str, int))
                } | set().union(*(record_ids(v) for v in value.values()))
            if isinstance(value, list):
                return set().union(*(record_ids(v) for v in value)) if value else set()
            return set()

        identities = sorted(set().union(*(record_ids(s["observation"]) for s in steps)))
        group_id = (
            "task_"
            + digest(
                identities
                or sorted(
                    {s["source_id"] + ":" + digest(s["observation"]) for s in steps if s["status"] == "succeeded"}
                )
            )[:24]
        )
        actual_plan = validation["normalized_plan"]
        supports = {r["requirement_id"]: r for r in validation["audit"]["grounding"]}
        requirements = []
        for requirement in draft.requirements:
            row = supports.get(requirement.requirement_id, {})
            sets = [set(ids) for ids in row.get("support_sets", []) if set(ids) <= retained]
            requirements.append(
                {
                    "requirement_id": requirement.requirement_id,
                    "description": requirement.description,
                    "evidence_steps": sorted(min(sets, key=len)) if sets else [],
                    "support_sets": [sorted(ids) for ids in sets],
                    "grounding": row,
                    "aspect_ids": requirement.aspect_ids,
                }
            )
        sample = {
            "schema_version": "1.0",
            "sample_id": stable_sample_id,
            "task_group_id": group_id,
            "fingerprint": fingerprint,
            "run_id": run_id,
            "question": draft.question,
            "public_context": draft.public_context,
            "reference_answer": draft.reference_answer,
            "task_type": draft.task_type,
            "aspects": [a.model_dump() for a in draft.aspects],
            "integration_goal": draft.integration_goal,
            "collection": collection,
            "status": status,
            "outcome": "evidence_sufficient" if collection != "auxiliary" else "insufficient_evidence",
            "termination_reason": "declared_information_requirements_met"
            if collection != "auxiliary"
            else "declared_requirements_not_established",
            "reference_plan": actual_plan,
            "steps": steps,
            "requirements": requirements,
            "validation": validation,
            "answer_quality": review.quality,
            "answer_supervision_eligible": bool(draft.reference_answer.strip())
            and review.question_supported
            and review.quality == "evidence_consistent"
            and not review.revised_answer,
            "answer_review": review.model_dump(),
            "alternatives": [
                {"variant": v["variant"], "plan": v["plan"], "validation": v["validation"], "steps": v["steps"]}
                for v in variants
                if v is not selected
            ],
            "selection_criterion": "prefer eligible integrative variants, then fewest retained semantic actions among eligible variants; not minimum time or money",
            "catalog_views": {"all": self.catalog(run_id)},
            "decision_contexts": [],
            "environment": {
                "capability_catalog_version": "1.0",
                "registry_snapshot_id": cursor["registry_ref"],
                "as_of": utcnow(),
            },
            "construction": {
                "research_scope": self.request(run_id).research_scope,
                "composition_mode": self.request(run_id).composition_mode,
                "note": draft.construction_note,
                "research_session": self.session(run_id),
                "composition_revision": cursor.get("composition_revision", 0),
                "before_repair_artifact": cursor.get("composition_original_artifact"),
                "decision_origin": "verified_reference",
                "input_view_kind": "public_replay_state",
                "prompt_versions": {
                    name: digest(prompt(name))
                    for name in ("design", "research", "compose", "synthesize", "audit", "review", "translation")
                },
            },
            "created": utcnow(),
        }
        if self.request(run_id).orchestration_mode == "identity_evidence":
            sample["construction"]["orchestration_mode"] = "identity_evidence"
            sample["construction"]["orchestration_prompt_version"] = digest([IDENTITY_INSTRUCTIONS, RESEARCH_INSTRUCTIONS, AUDIT_INSTRUCTIONS])
            sample["semantic_task"] = {
                "supervision_only": True,
                "integration_goal": draft.integration_goal,
                "information_requirements": requirements,
                "investigation_needs": self.store.get(cursor["research_brief_ref"])["aspects"],
                "note": "Construction dependencies are not verified optimal solution dependencies.",
            }
        if self.strategy(run_id):
            sample["construction"]["orchestration_mode"] = self.strategy(run_id)
            sample["construction"]["strategy_version"] = STRATEGIES[self.strategy(run_id)].version
            sample["construction"]["prompt_versions"].update({name: digest(prompt(name)) for name in ("strategy_design", "strategy_synthesize")})
            sample["construction"]["strategy_instructions_version"] = digest([strategy_instructions(self.strategy(run_id), phase) for phase in ("design", "research", "compose", "audit")])
            sample["semantic_task"] = {
                "supervision_only": True,
                "blueprint": self.store.get(cursor["blueprint_ref"]),
                "information_requirements": requirements,
                "investigation_needs": self.store.get(cursor["research_brief_ref"])["aspects"],
                "note": "Investigation dependencies are not claimed optimal execution order.",
            }
        sample["training_qualification"] = qualifications(sample)
        sample["trajectory_lineage"] = trajectory_lineage(self.store.steps(run_id, self.session(run_id)), steps, actual_plan)
        sample_id = self.store.save_sample(run_id, sample)
        self.store.event(
            run_id,
            "sample.saved" if sample_id else "sample.duplicate",
            {"sample_id": sample_id, "question": draft.question, "collection": collection},
        )
        feedback = {
            "question": draft.question,
            "collection": collection,
            "integrative": validation["integration"]["eligible"],
            "integration_feedback": validation["integration"]["issues"],
            "handoff_feedback": validation.get("handoff", {}),
            "actual_aspect_coverage": validation["integration"]["aspects"],
            "joint_requirements": validation["integration"]["joint_requirements"],
            "missing_information": [row for row in validation["audit"]["grounding"] if not row["supported"]],
            "question_supported": review.question_supported,
            "question_evidence_issues": review.issues if not review.question_supported else [],
            "duplicate": sample_id is None,
            "next_instruction": "Address the specific unsupported information or change the question. Each individual aspect needs evidence; a synthesis of two aspects is not a third aspect. Seek a different information combination, not a paraphrase.",
        }
        self.feedback(run_id, "Candidate result: " + canonical(feedback))
        self.change(
            run_id,
            "translate" if sample_id and self.request(run_id).translate else "next",
            sample_id=sample_id,
            candidate_feedback=feedback,
            rejected_reason=None,
        )

    async def translate(self, run_id: str) -> None:
        cursor = self.cursor(run_id)
        sample_id = cursor.get("sample_id")
        if not sample_id:
            self.change(run_id, "next")
            return
        sample = self.store.sample(sample_id)
        if sample.get("translation"):
            self.change(run_id, "next")
            return
        translation = await self.gateway.ask(
            run_id,
            f"{run_id}:translation:{sample_id}",
            "translation",
            "zh",
            Translation,
            [
                {"role": "system", "content": prompt("translation")},
                {
                    "role": "user",
                    "content": canonical(
                        {
                            "question": sample["question"],
                            "reference_answer": sample["reference_answer"],
                            "public_context": sample["public_context"],
                        }
                    ),
                },
            ],
            output_tokens=5000,
        )
        self.store.set_translation(
            sample_id,
            {
                **translation.model_dump(),
                "canonical_sample_id": sample_id,
                "language": "zh",
                "text_origin": "translation",
                "model": self.gateway.config.model,
                "source_version": sample["fingerprint"],
                "created": utcnow(),
            },
        )
        self.store.event(run_id, "translation.completed", {"sample_id": sample_id}, "translation")
        if cursor.get("translation_only"):
            self.write(run_id, status="completed")
        else:
            self.change(run_id, "next")

    async def next_candidate(self, run_id: str) -> None:
        counted = self.target_progress(run_id)
        if counted >= self.request(run_id).target_count:
            self.write(run_id, status="completed")
            self.store.event(run_id, "run.completed", {"target_samples": counted, "usage": self.store.usage(run_id)})
            return
        self.change(
            run_id,
            "research",
            candidate=self.cursor(run_id).get("candidate", 0) + 1,
            research_brief_ref=None,
            blueprint_ref=None,
            composition_revision=0,
            composition_feedback=None,
            composition_original_artifact=None,
            agenda_revised=False,
            plan_stalls=0,
            aspect_findings=[],
            aspect_index=0,
            aspect_decisions=0,
        )

    async def delegate(self, run_id: str, subtask: str) -> None:
        cursor = self.cursor(run_id)
        branch = cursor.get("active_branch")
        if not branch:
            branches = cursor.get("delegations", 0)
            if branches >= 2:
                self.feedback(run_id, "Delegation limit reached; continue with available findings.")
                return
            branch = {
                "session": f"{run_id}:branch{branches + 1}",
                "subtask": subtask,
                "iteration": 0,
                "index": 0,
                "plan_ref": None,
            }
            self.change(run_id, "research", active_branch=branch, delegations=branches + 1)
            self.store.add_message(run_id, branch["session"], "user", canonical({"subtask": subtask}))
            self.store.event(
                run_id,
                "subtask.started",
                {"session_id": branch["session"], "goal": subtask, "parent_session": self.session(run_id)},
            )
        session = branch["session"]
        while branch["iteration"] < 3:
            if not branch["plan_ref"]:
                self.gateway.check_budget(run_id)
                messages = await self.context.prepare(
                    run_id,
                    session,
                    prompt("research")
                    + "\nWork only on the delegated subtask. Do not delegate. At most 3 actions per plan. Stop when sufficient.",
                    self.catalog(run_id),
                )
                decision = await self.gateway.ask(
                    run_id, session, "branch_research", str(branch["iteration"]), Decision, messages
                )
                self.store.add_message(run_id, session, "assistant", decision.model_dump_json())
                if decision.kind != "plan":
                    break
                existing = {s["local_id"] for s in self.store.steps(run_id, session)}
                if existing & {a.step_id for a in decision.actions}:
                    self.store.add_message(run_id, session, "user", "Use new step IDs; previous actions are immutable.")
                    branch["iteration"] += 1
                    self.change(run_id, "research", active_branch=branch)
                    continue
                branch["plan_ref"] = self.store.put([a.model_dump() for a in decision.actions])
                branch["index"] = 0
                self.change(run_id, "research", active_branch=branch)
            actions = self.store.get(branch["plan_ref"])
            while branch["index"] < len(actions):
                action = Action.model_validate(actions[branch["index"]])
                self.gateway.check_budget(run_id, next_tool=not action.capability_id.startswith("context."))
                results = {
                    s["local_id"]: s["observation"]
                    for s in self.store.steps(run_id, session)
                    if s["status"] in {"succeeded", "empty"}
                }
                step = await self.registry.execute(
                    action, run_id, session, "delegated_construction", results, self.request(run_id).source_ids
                )
                self.store.add_message(
                    run_id,
                    session,
                    "user",
                    canonical(
                        {"step_id": action.step_id, "status": step["status"], "observation": step["observation"]}
                    ),
                )
                branch["index"] += 1
                self.change(run_id, "research", active_branch=branch)
            branch.update(iteration=branch["iteration"] + 1, index=0, plan_ref=None)
            self.change(run_id, "research", active_branch=branch)
        branch_steps = self.store.steps(run_id, session)
        handoff = {
            "session_id": session,
            "subtask": subtask,
            "findings": [
                {
                    "branch_step_id": s["id"],
                    "step_id": s["local_id"],
                    "status": s["status"],
                    "observation": s["observation"],
                }
                for s in branch_steps
            ],
            "notice": "Construction material only. Reference plans must rediscover public parameters.",
        }
        self.store.add_message(run_id, self.session(run_id), "user", canonical(handoff))
        self.store.event(
            run_id,
            "subtask.completed",
            {"session_id": session, "handoff_ref": self.store.put(handoff), "step_count": len(branch_steps)},
        )
        self.change(run_id, "research", active_branch=None)
