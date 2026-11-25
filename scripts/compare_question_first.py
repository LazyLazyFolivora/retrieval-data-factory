"""Compare question-first composition with saved same-evidence candidates.

Runs only against explicitly listed local acceptance samples. It writes no DB
state and never changes production prompts. Usage:
python scripts/compare_question_first.py --samples workspace/handoff-acceptance --output workspace/question-first-pilot.json
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import httpx

SAMPLE_IDS = (
    "sample_1e079c76b1074e5cc19fe94e",  # disclosed graph/label facts
    "sample_773e89655ead04ec2ff34368",  # useful roles, hidden trial names
    "sample_be6d5d1913e7ac222f5535df",  # asserted graph association
    "sample_365d960fda74453ee9bce84c",  # disclosed molecular pathways
)

SYSTEM = """You write a natural English biomedical research question from observed materials. Return one JSON object with question, retrieval_unknowns, and scope_note. Do not write an answer. The solver will see only your question, not these materials or their identifiers. Ask the solver to discover and combine complementary facts from at least two distinct information sources, if the materials really permit it. Entity names and a broad research direction can be public; observed relationships, mechanisms, indication results, trial names, paper identifiers and conclusions must remain to be found unless the user would ordinarily know them. Do not introduce a relation the materials do not establish. Make the required comparison or explanation explicit, preserving populations, species, and uncertainty. If the materials do not support a coherent cross-source question, set question to empty and explain why in scope_note. retrieval_unknowns must name the information the solver needs to discover, not the discovered answer. JSON only."""

ROLE_INSTRUCTION = """Before writing the question, use source_roles as obligations rather than facts. Preserve at least one distinct, nontrivial unknown for each source role that the available evidence can actually support; if two sources only repeat the same finding, omit the duplicate and explain why a cross-source question is infeasible. The public question must ask for each retained role without saying its result. Return role_mapping as a list of {source_id, question_obligation}; an empty or unsupported role must not be counted. Do not force every available source into the question."""


def evidence_view(sample: dict) -> list[dict]:
    selected = {sid for need in sample["requirements"] for sid in need["evidence_steps"]}
    return [
        {"step_id": step["local_id"], "source_id": step["source_id"],
         "observation": json.dumps(step["observation"], ensure_ascii=False)[:6500]}
        for step in sample["steps"] if step["local_id"] in selected
    ]


def source_roles(sample: dict) -> list[dict]:
    by_step = {step["local_id"]: step["source_id"] for step in sample["steps"]}
    roles = {}
    for requirement in sample["requirements"]:
        sources = {by_step[sid] for sid in requirement["evidence_steps"] if sid in by_step}
        if len(sources) == 1:
            roles.setdefault(next(iter(sources)), []).append(requirement["description"])
    return [{"source_id": source, "potential_obligations": descriptions} for source, descriptions in roles.items()]


def generate(client: httpx.Client, base_url: str, model: str, sample: dict, mode: str) -> dict:
    content = {
        "research_direction": sample["construction"]["research_scope"],
        "evidence": evidence_view(sample),
        "instruction": "A question must leave each needed discovery unknown to the solver; do not prepend findings as given facts.",
    }
    if mode == "roles":
        content["source_roles"] = source_roles(sample)
    response = client.post(
        base_url.rstrip("/") + "/chat/completions",
        json={"model": model, "temperature": 0.25, "max_tokens": 1200,
              "response_format": {"type": "json_object"},
              "chat_template_kwargs": {"enable_thinking": False},
              "messages": [{"role": "system", "content": SYSTEM + ("\n" + ROLE_INSTRUCTION if mode == "roles" else "")},
                           {"role": "user", "content": json.dumps(content, ensure_ascii=False)}]},
        timeout=180,
    )
    response.raise_for_status()
    payload = response.json()
    answer = json.loads(payload["choices"][0]["message"]["content"])
    if not isinstance(answer.get("question"), str) or not isinstance(answer.get("retrieval_unknowns"), list):
        raise ValueError("Question-first response lacks required fields")
    return {"proposal": answer, "usage": payload.get("usage", {})}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", default=os.getenv("FACTORY_PILOT_MODEL_URL"), required=not os.getenv("FACTORY_PILOT_MODEL_URL"))
    parser.add_argument("--model", default="Qwen3.6-FP8")
    parser.add_argument("--mode", choices=["plain", "roles"], default="plain")
    args = parser.parse_args()
    rows = []
    headers = {"Authorization": "Bearer " + os.environ["FACTORY_MODEL_API_KEY"]} if os.getenv("FACTORY_MODEL_API_KEY") else {}
    with httpx.Client(headers=headers) as client:
        for sample_id in SAMPLE_IDS:
            path = args.samples / (sample_id + ".json")
            sample = json.loads(path.read_text(encoding="utf-8"))
            record = {"sample_id": sample_id, "mode": args.mode, "model": args.model,
                      "temperature": 0.25, "max_tokens": 1200,
                      "system_prompt": SYSTEM + ("\n" + ROLE_INSTRUCTION if args.mode == "roles" else ""),
                      "research_direction": sample["construction"]["research_scope"],
                      "source_roles": source_roles(sample) if args.mode == "roles" else None,
                      "original_question": sample["question"],
                      "evidence_sources": sorted({item["source_id"] for item in evidence_view(sample)})}
            record["input_evidence_view"] = evidence_view(sample)
            selected = {sid for need in sample["requirements"] for sid in need["evidence_steps"]}
            record["truncation"] = [
                {"step_id": step["local_id"], "original_characters": len(json.dumps(step["observation"], ensure_ascii=False)),
                 "visible_characters": len(json.dumps(step["observation"], ensure_ascii=False)[:6500])}
                for step in sample["steps"] if step["local_id"] in selected
            ]
            try:
                record.update(generate(client, args.base_url, args.model, sample, args.mode))
            except (httpx.HTTPError, ValueError, KeyError, json.JSONDecodeError) as exc:
                record["error"] = str(exc)
            rows.append(record)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({"sample_id": sample_id, "question": record.get("proposal", {}).get("question"),
                              "error": record.get("error")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
