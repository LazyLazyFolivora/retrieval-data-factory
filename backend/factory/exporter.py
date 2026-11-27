from __future__ import annotations

import copy
import json
import zipfile
from collections import Counter
from typing import Any

from .contracts import ExportRequest, uid, utcnow
from .store import Store, digest
from .synthesis import is_integrative
from .training_handoff import question_split_groups, route_fingerprint, task_variant_key
from .validation import reference_ids


def ready_actions(plan: list[dict], history: list[str]) -> list[dict]:
    """Known reference actions executable from the visible replay state."""
    done = set(history)
    choices = []
    for action in plan:
        if action["step_id"] in done:
            continue
        prerequisites = set(action.get("depends_on", [])) | reference_ids(action.get("semantic_args", {}))
        condition = action.get("condition")
        if condition:
            prerequisites.add(condition["from_step"])
        if action["capability_id"] == "context.read":
            prerequisites.add(action["semantic_args"]["step_id"])
        if prerequisites <= done:
            choices.append(action)
    return choices


def learning_views(sample: dict[str, Any]) -> dict[str, Any]:
    # References are sample-local. No repeated history or catalog payload per step.
    transitions = []
    history = []
    actions = {a["step_id"]: a for a in sample["reference_plan"]}
    verified = sample["collection"] == "core" or bool(
        sample.get("training_qualification", {}).get("planner_reference_supervision")
    )
    for step in sample["steps"]:
        action = actions.get(step["local_id"], step["action"])
        transitions.append(
            {
                "input": {
                    "public_fields": ["question", "public_context", "catalog_views", "environment"],
                    "observation_step_ids": list(history),
                },
                "target": action,
                "acceptable_next_actions": ready_actions(sample["reference_plan"], history),
                "decision_origin": "verified_reference" if verified else "unverified_reference",
                "input_view_kind": "public_replay_state",
            }
        )
        history.append(step["local_id"])
    if verified:
        transitions.append(
            {
                "input": {
                    "public_fields": ["question", "public_context", "catalog_views", "environment"],
                    "observation_step_ids": history,
                },
                "target": {"control": "stop", "reason": "declared_information_requirements_met"},
                "acceptable_next_actions": [{"control": "stop", "reason": "declared_information_requirements_met"}],
                "decision_origin": "verified_reference",
                "input_view_kind": "public_replay_state",
            }
        )
    return {
        "problem_to_plan": {
            "input_fields": ["question", "public_context", "catalog_views", "environment"],
            "target_field": "reference_plan",
            "decision_origin": "verified_reference" if verified else "unverified_reference",
        },
        "state_to_action": transitions,
    }


def materialize_input(sample: dict[str, Any], transition: dict[str, Any]) -> dict[str, Any]:
    """Build a training input without the answer, future returns or construction context."""
    spec = transition["input"]
    allowed = {"question", "public_context", "catalog_views", "environment"}
    if not set(spec["public_fields"]) <= allowed:
        raise ValueError("Private field requested in a planning input")
    result = {key: copy.deepcopy(sample[key]) for key in spec["public_fields"]}
    by_id = {s["local_id"]: s for s in sample["steps"]}
    result["observations"] = [
        {
            "step_id": sid,
            "action": {
                "capability_id": by_id[sid]["action"]["capability_id"],
                "source_id": by_id[sid]["action"].get("source_id"),
                "semantic_args": copy.deepcopy(by_id[sid]["action"].get("semantic_args", {})),
            },
            "status": by_id[sid]["status"],
            "observation": copy.deepcopy(by_id[sid]["observation"]),
        }
        for sid in spec["observation_step_ids"]
    ]
    return result


def minimal_planner_sample(sample: dict[str, Any]) -> dict[str, Any]:
    """One self-contained reference route with only visible planner state and labels."""
    transitions = []
    for turn in sample["learning_views"]["state_to_action"]:
        target = turn["target"]
        transitions.append({
            "history_step_ids": turn["input"]["observation_step_ids"],
            "target_step_id": target.get("step_id", "stop"),
            "acceptable_step_ids": [item.get("step_id", "stop") for item in turn["acceptable_next_actions"]],
        })
    observations = [
        {
            "step_id": step["local_id"],
            "action": {
                "capability_id": step["action"]["capability_id"],
                "source_id": step["action"].get("source_id"),
                "semantic_args": copy.deepcopy(step["action"].get("semantic_args", {})),
            },
            "status": step["status"],
            "observation": copy.deepcopy(step["observation"]),
        }
        for step in sample["steps"]
    ]
    return {
        "schema_version": "planner-minimal-v1",
        "sample_id": sample["sample_id"],
        "split_group_id": sample["split_group_id"],
        "split": sample["split"],
        "collection": sample["collection"],
        "question": sample["question"],
        "public_context": sample["public_context"],
        "catalog_views": sample["catalog_views"],
        "environment": sample["environment"],
        "reference_plan": sample["reference_plan"],
        "observations": observations,
        "transitions": transitions,
    }


def export_dataset(store: Store, request: ExportRequest) -> dict[str, Any]:
    export_id = uid("export_")
    directory = store.root / "exports" / export_id
    directory.mkdir(parents=True)
    source_rows = [
        row
        for row in store.samples()
        if not request.run_ids or row["run_id"] in request.run_ids
    ]
    rows = [row for row in source_rows if row["collection"] in request.collections]
    split_groups = question_split_groups([store.sample(row["id"]) for row in source_rows])
    files: Counter[str] = Counter()
    excluded = Counter()
    evidence_refs: set[str] = set()
    group_splits: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    samples_written = 0
    candidates = []
    for row in reversed(rows):
        sample = store.sample(row["id"])
        if request.integrative_only and not is_integrative(sample):
            excluded["not_integrative"] += 1
            continue
        qualification = sample.get("training_qualification", {})
        qualification_field = {
            "planner_reference": "planner_reference_supervision",
            "planner_minimal": "planner_reference_supervision",
            "planner": "planner_supervision",
            "planner_weak": "planner_weak_supervision",
            "answer": "answer_supervision",
        }.get(request.training_purpose)
        if qualification_field and not qualification.get(qualification_field, False):
            excluded["not_qualified_for_" + request.training_purpose] += 1
            continue
        if "en" not in request.languages and "zh" in request.languages and not sample.get("translation"):
            excluded["translation_pending"] += 1
            continue
        candidates.append(sample)
    # Prefer explicit planner-qualified variants, then checked answers. All originals
    # remain in the library; this changes the release, never the stored research.
    candidates.sort(key=lambda s: (
        bool(s.get("training_qualification", {}).get("planner_supervision")),
        bool(s.get("answer_supervision_eligible")),
    ), reverse=True)
    group_counts = Counter(task_variant_key(s) for s in candidates)
    written_groups = set()
    written_tasks = set()
    for sample in candidates:
        group_id = sample["task_group_id"]
        split_group_id = split_groups[sample["sample_id"]]
        task_key = task_variant_key(sample)
        if not request.include_task_variants and task_key in written_tasks:
            excluded["task_variant"] += 1
            continue
        translation = sample.pop("translation", None)
        sample["training_weight"] = 1 / group_counts[task_key] if request.include_task_variants else 1.0
        sample["task_variant_key"] = task_key
        sample["route_fingerprint"] = route_fingerprint(sample["reference_plan"])
        group_id = sample["task_group_id"]
        split = group_splits.setdefault(
            split_group_id,
            "test"
            if int(digest(split_group_id)[:8], 16) % 100 >= 90
            else "validation"
            if int(digest(split_group_id)[:8], 16) % 100 >= 80
            else "train",
        )
        sample["split"] = split
        sample["split_group_id"] = split_group_id
        sample["learning_views"] = learning_views(sample)
        sample["language"] = "en"
        sample["canonical_language"] = "en"
        sample["text_origin"] = "generated"
        wrote = False
        for language in request.languages:
            if request.training_purpose == "planner_minimal" and language != "en":
                continue
            if (sample["sample_id"], language) in seen:
                continue
            seen.add((sample["sample_id"], language))
            view = copy.deepcopy(sample)
            if language == "zh":
                if not translation:
                    excluded["translation_pending"] += 1
                    continue
                view.update(
                    question=translation["question"],
                    reference_answer=translation["reference_answer"],
                    public_context=translation.get("public_context", {}),
                    language="zh",
                    text_origin="translation",
                )
                view["translation"] = {
                    k: v for k, v in translation.items() if k not in {"question", "reference_answer", "public_context"}
                }
                view["learning_views"] = learning_views(view)
                view["learning_views"]["input_language_provenance"] = (
                    "translation-derived; tool observations and original execution remain unchanged"
                )
            if request.training_purpose == "planner_minimal":
                view = minimal_planner_sample(view)
                filename = "dataset.jsonl"
            else:
                base = "dataset" if sample["collection"] == "core" else sample["collection"]
                filename = base + (".zh" if language == "zh" else "") + ".jsonl"
            with (directory / filename).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(view, ensure_ascii=False, separators=(",", ":")) + "\n")
            files[filename] += 1
            wrote = True
        if request.training_purpose != "planner_minimal":
            for step in [
                *sample["steps"],
                *(step for variant in sample.get("alternatives", []) for step in variant["steps"]),
            ]:
                evidence_refs.update(step.get("raw_refs", []))
                if step.get("raw_observation_ref"):
                    evidence_refs.add(step["raw_observation_ref"])
        samples_written += int(wrote)
        if wrote:
            written_groups.add(group_id)
            written_tasks.add(task_key)
    manifest = {
        "schema_version": "1.0",
        "export_id": export_id,
        "created": utcnow(),
        "request": request.model_dump(),
        "independent_samples": len(written_tasks),
        "evidence_groups": len(written_groups),
        "split_groups": len(group_splits),
        "sample_variants": samples_written,
        "files": dict(files),
        "excluded": dict(excluded),
        "group_split_policy": "frozen-release task and near-question groups (token Jaccard >= 0.55); 80/10/10 hash; translations share split",
        "evidence_objects": sorted(evidence_refs) if request.include_evidence else [],
        "notes": [
            "Required visible observations are embedded even when full evidence is omitted.",
            "Reference supervision is not a claim of actual public-question model choices.",
            "Auxiliary traces and stop actions are not automatically optimal targets.",
            "Task count uses exact normalized requirements plus recorded route and public context; semantic paraphrase detection is not guaranteed.",
            "Task and near-question groups control splits, not deletion. Weights sum to one per task within each language; translations are not independent tasks.",
            "Legacy samples without explicit qualification are excluded from purpose-filtered training releases.",
            "planner_weak contains replayed multi-source reference supervision; it is not an independently solved or optimal route.",
            "planner_reference includes replayed, evidence-sufficient reference routes regardless of aspect or source count.",
            "acceptable_next_actions contains only ready actions from the known reference route, not every valid action in the world.",
        ],
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    archive = directory / "dataset.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.write(directory / "manifest.json", "manifest.json")
        for filename in files:
            bundle.write(directory / filename, filename)
        if request.include_evidence:
            for key in sorted(evidence_refs):
                path = store.blob_path(key)
                if path.exists():
                    bundle.write(path, "evidence/" + key + ".json")
                else:
                    raise ValueError("Referenced evidence object is missing: " + key)
    result = {**manifest, "archive": archive.name, "size_bytes": archive.stat().st_size}
    with store.connect() as db:
        db.execute(
            "INSERT INTO exports VALUES(%s,%s,%s,%s)",
            (export_id, "completed", json.dumps(result, ensure_ascii=False), utcnow()),
        )
    return result
