"""Opt-in, bounded frozen-evidence comparison using the production model gateway.

No retrieval and no dataset insertion. Every attempt, including failure, is retained.
Run with: python -m factory.evaluate_composition --corpus ... --output ...
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import sys
from pathlib import Path

import httpx

from .attribution import compose_attributed
from .contracts import Budget, RunRequest, SynthesisQuestion, uid, utcnow
from .evidence_graph import EvidenceComposition, synthesis_instructions, validate_evidence_graph
from .evidence_plan import compile_evidence_plan
from .model import Gateway
from .settings import load_settings
from .store import Store, canonical, digest
from .synthesis import evidence_units, material_identities


async def evaluate(corpus_path: Path, output: Path, repeats: int, protocol: str = "graph") -> None:
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    settings = load_settings()
    if settings.model.output_tokens < 8192:
        raise ValueError("This protocol requires the same 8192 output allowance in both arms")
    if not corpus or not 1 <= repeats <= 5:
        raise ValueError("Use a nonempty frozen corpus and 1–5 repeats")
    if protocol not in {"graph", "attribution"}:
        raise ValueError("Unknown comparison protocol")
    for data in corpus.values():
        if not data["packet"]["actual_aspect_evidence"]:
            raise ValueError("Frozen packets must contain actual evidence")
        original = {step["local_id"]: step for step in data["steps"]}
        for item in data["packet"]["actual_aspect_evidence"]:
            if item["observation"] != original[item["step_id"]]["observation"]:
                raise ValueError("Frozen packet must match its recorded observations")
    source = Path(__file__).parent
    files = [
        "contracts.py",
        "model.py",
        "evidence_graph.py",
        "evaluate_composition.py",
        "prompts/synthesize.md",
        "prompts/evidence_graph.md",
        "attribution.py",
        "prompts/attribute_select.md",
        "prompts/attribute_generate.md",
        "prompts/revise_evidence.md",
    ]
    result = {
        "protocol": {
            "started": utcnow(),
            "comparison": protocol,
            "model": settings.model.model,
            "output_tokens": 8192,
            "temperature": 0.25,
            "repairs": False,
            "retrieval": False,
            "repeats": repeats,
            "corpus_digest": digest(corpus),
            "source_hashes": {name: hashlib.sha256((source / name).read_bytes()).hexdigest() for name in files},
        },
        "results": [],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    # Never silently replace a previous experimental result.
    with output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    store = Store(settings.workspace_path, settings.database)
    semaphore = asyncio.Semaphore(2)
    try:
        async with httpx.AsyncClient(trust_env=False) as client:

            async def one(label: str, mode: str, repeat: int, parent: dict | None = None) -> dict:
                async with semaphore:
                    data = corpus[label]
                    run = store.create_run(
                        RunRequest(
                            research_scope=f"Frozen composition diagnostic: {label} {mode} {repeat}",
                            target_count=1,
                            translate=False,
                            composition_mode="direct" if mode == "revise_once" else mode,
                            budget=Budget(
                                max_model_calls=4, max_tool_calls=2, max_total_tokens=120000, max_seconds=900
                            ),
                        ),
                        status="checking",
                        phase="diagnostic",
                        lease_owner=uid("diagnostic_"),
                        lease_seconds=1200,
                    )
                    row = {
                        "case": label,
                        "mode": mode,
                        "repeat": repeat,
                        "run_id": run["id"],
                        "packet_digest": digest(data["packet"]),
                    }
                    try:
                        gateway = Gateway(settings.model, store, client)
                        visible = {item["step_id"] for item in data["packet"]["actual_aspect_evidence"]}
                        if mode == "attribution_first":
                            response = await compose_attributed(
                                gateway,
                                run["id"],
                                run["id"] + ":eval",
                                data["packet"]["research_scope"],
                                [step for step in data["steps"] if step["local_id"] in visible],
                                [],
                                repair=False,
                            )
                            with store.connect() as db:
                                artifact = db.execute(
                                    "SELECT payload_ref FROM artifacts WHERE run_id=%s AND kind=%s ORDER BY created DESC LIMIT 1",
                                    (run["id"], "composition.attribution"),
                                ).fetchone()
                            row["attribution"] = store.get(artifact["payload_ref"])
                        else:
                            schema = EvidenceComposition if mode == "evidence_graph" else SynthesisQuestion
                            if mode == "revise_once":
                                row["initial_run_id"] = parent["run_id"]
                                previous = parent.get("candidate") or parent.get("raw_output")
                                if not previous:
                                    raise ValueError("No original model output is available for the one-shot revision")
                                messages = [
                                    {
                                        "role": "system",
                                        "content": (source / "prompts/revise_evidence.md").read_text(encoding="utf-8"),
                                    },
                                    {
                                        "role": "user",
                                        "content": canonical(
                                            {"evidence_packet": data["packet"], "previous_candidate": previous}
                                        ),
                                    },
                                ]
                            else:
                                messages = [
                                    {"role": "system", "content": synthesis_instructions(mode)},
                                    {"role": "user", "content": canonical(data["packet"])},
                                ]
                            response = await gateway.ask(
                                run["id"],
                                run["id"] + ":eval",
                                "compose_comparison",
                                "draft",
                                schema,
                                messages,
                                output_tokens=8192,
                                repair=False,
                            )
                        draft = response.draft if mode == "evidence_graph" else response
                        row["candidate"] = draft.model_dump()
                        selected = {sid for req in draft.requirements for sid in req.evidence_steps}
                        row["hidden_selected_steps"] = sorted(selected - visible)
                        if mode == "evidence_graph":
                            row["evidence_graph"] = response.evidence_graph.model_dump()
                            row["graph_validation"] = validate_evidence_graph(
                                response, [s for s in data["steps"] if s["local_id"] in visible]
                            )
                        identities = material_identities(data["steps"])
                        row["selected_material_count"] = len(
                            {
                                unit["id"]
                                for step in data["steps"]
                                if step["local_id"] in selected
                                for unit in evidence_units(step, identities)
                            }
                        )
                        try:
                            compiled = compile_evidence_plan(draft, data["steps"])
                            row["compiled_plan"] = [a.model_dump() for a in compiled.reference_plan]
                        except ValueError as exc:
                            row["compilation_error"] = str(exc)
                    except Exception as exc:
                        row["error"] = type(exc).__name__ + ": " + str(exc)
                        if mode == "attribution_first":
                            with store.connect() as db:
                                artifacts = db.execute(
                                    "SELECT kind,payload_ref FROM artifacts WHERE run_id=%s AND kind IN (%s,%s)",
                                    (run["id"], "composition.attribution_selection", "composition.invalid_attribution"),
                                ).fetchall()
                            row["attribution_diagnostics"] = {a["kind"]: store.get(a["payload_ref"]) for a in artifacts}
                            row["stage_outputs"] = {}
                            row["failed_stage"] = "attribution_mapping"
                            call = None
                            for stage in ("attribute_select", "attribute_generate"):
                                stage_call = store.call(run["id"] + f":eval:model:compose:{stage}:attempt0")
                                if stage_call:
                                    call = stage_call
                                    if stage_call["status"] != "succeeded":
                                        row["failed_stage"] = stage
                                    if stage_call.get("response_ref"):
                                        row["stage_outputs"][stage] = store.get(stage_call["response_ref"])
                        else:
                            call = store.call(run["id"] + ":eval:model:compose_comparison:draft:attempt0")
                        if call and call.get("response_ref"):
                            row["raw_output"] = store.get(call["response_ref"]).get("content", "")
                    finally:
                        row["incremental_usage"] = store.usage(run["id"])
                        row["usage"] = {
                            key: value + (parent["usage"].get(key, 0) if parent else 0)
                            for key, value in row["incremental_usage"].items()
                        }
                        store.artifact(run["id"], "diagnostic.composition", row)
                        store.update_run(run["id"], status="checked", error=row.get("error", ""))
                        store.release(run["id"], run["lease_owner"])
                        result["results"].append(row)
                        output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                    print(
                        json.dumps(
                            {k: row.get(k) for k in ("case", "mode", "repeat", "error", "graph_validation", "usage")},
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                    return row

            async def control(label: str, repeat: int) -> None:
                initial = await one(label, "direct", repeat)
                await one(label, "revise_once", repeat, initial)

            modes = ("direct", "evidence_graph") if protocol == "graph" else ("control", "attribution_first")
            jobs = [(label, mode, repeat) for repeat in range(repeats) for label in corpus for mode in modes]
            random.Random(20261125).shuffle(jobs)
            await asyncio.gather(
                *(
                    control(label, repeat) if mode == "control" else one(label, mode, repeat)
                    for label, mode, repeat in jobs
                )
            )
        result["protocol"]["finished"] = utcnow()
        result["protocol"]["actual_usage"] = {
            key: sum(row["incremental_usage"][key] for row in result["results"])
            for key in result["results"][0]["incremental_usage"]
        }
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        store.close()


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--protocol", choices=["graph", "attribution"], default="graph")
    args = parser.parse_args()
    asyncio.run(evaluate(args.corpus, args.output, args.repeats, args.protocol))


if __name__ == "__main__":
    main()
