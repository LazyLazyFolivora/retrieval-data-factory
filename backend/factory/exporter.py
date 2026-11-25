from __future__ import annotations

import copy
import json
import zipfile
from collections import Counter
from typing import Any

from .contracts import ExportRequest, uid, utcnow
from .store import Store, digest
from .synthesis import is_integrative
from .training_handoff import route_fingerprint, task_variant_key


def learning_views(sample: dict[str, Any]) -> dict[str, Any]:
    # References are sample-local. No repeated history or catalog payload per step.
    transitions = []
    history = []
    actions = {a["step_id"]: a for a in sample["reference_plan"]}
    for step in sample["steps"]:
        action = actions.get(step["local_id"], step["action"])
        transitions.append(
            {
                "input": {
                    "public_fields": ["question", "public_context", "catalog_views", "environment"],
                    "observation_step_ids": list(history),
                },
                "target": action,
                "decision_origin": "verified_reference" if sample["collection"] == "core" else "unverified_reference",
                "input_view_kind": "public_replay_state",
            }
        )
        history.append(step["local_id"])
    if sample["collection"] == "core":
        transitions.append(
            {
                "input": {
                    "public_fields": ["question", "public_context", "catalog_views", "environment"],
                    "observation_step_ids": history,
                },
                "target": {"control": "stop", "reason": "declared_information_requirements_met"},
                "decision_origin": "verified_reference",
                "input_view_kind": "public_replay_state",
            }
        )
    return {
        "problem_to_plan": {
            "input_fields": ["question", "public_context", "catalog_views", "environment"],
            "target_field": "reference_plan",
            "decision_origin": "verified_reference" if sample["collection"] == "core" else "unverified_reference",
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
        {"step_id": sid, "status": by_id[sid]["status"], "observation": copy.deepcopy(by_id[sid]["observation"])}
        for sid in spec["observation_step_ids"]
    ]
    return result


def export_dataset(store: Store, request: ExportRequest) -> dict[str, Any]:
    export_id = uid("export_")
    directory = store.root / "exports" / export_id
    directory.mkdir(parents=True)
    rows = [
        row
        for row in store.samples()
        if row["collection"] in request.collections and (not request.run_ids or row["run_id"] in request.run_ids)
    ]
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
        if request.training_purpose != "all" and not qualification.get(request.training_purpose + "_supervision", False):
            excluded["not_qualified_for_" + request.training_purpose] += 1
            continue
        if "zh" in request.languages and not sample.get("translation"):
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
            group_id,
            "test"
            if int(digest(group_id)[:8], 16) % 100 >= 90
            else "validation"
            if int(digest(group_id)[:8], 16) % 100 >= 80
            else "train",
        )
        sample["split"] = split
        sample["learning_views"] = learning_views(sample)
        sample["language"] = "en"
        sample["canonical_language"] = "en"
        sample["text_origin"] = "generated"
        wrote = False
        for language in request.languages:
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
            base = "dataset" if sample["collection"] == "core" else sample["collection"]
            filename = base + (".zh" if language == "zh" else "") + ".jsonl"
            with (directory / filename).open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(view, ensure_ascii=False, separators=(",", ":")) + "\n")
            files[filename] += 1
            wrote = True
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
        "sample_variants": samples_written,
        "files": dict(files),
        "excluded": dict(excluded),
        "group_split_policy": "stable task-group hash 80/10/10; translations share split",
        "evidence_objects": sorted(evidence_refs) if request.include_evidence else [],
        "notes": [
            "Required visible observations are embedded even when full evidence is omitted.",
            "Reference supervision is not a claim of actual public-question model choices.",
            "Auxiliary traces and stop actions are not automatically optimal targets.",
            "Task count uses exact normalized requirements plus recorded route and public context; semantic paraphrase detection is not guaranteed.",
            "Evidence groups control splits, not deletion. Weights sum to one per task within each language; translations are not independent tasks.",
            "Legacy samples without explicit qualification are excluded from purpose-filtered training releases.",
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
