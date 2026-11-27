from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .contracts import Decision, RunRequest, uid
from .settings import ModelSettings
from .store import LeaseLost, Store, canonical, digest

T = TypeVar("T", bound=BaseModel)


def recover_complete_plan_prefix(schema: type[T], content: str) -> tuple[T, int] | None:
    """Keep complete leading actions when a plan ends in non-object fragments."""
    if not issubclass(schema, Decision):
        return None
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "plan":
        return None
    actions = payload.get("actions")
    if not isinstance(actions, list):
        return None
    prefix = next((index for index, action in enumerate(actions) if not isinstance(action, dict)), len(actions))
    if prefix == 0 or prefix == len(actions) or not all(isinstance(action, str) for action in actions[prefix:]):
        return None
    try:
        result = schema.model_validate({**payload, "actions": actions[:prefix]})
    except ValidationError:
        return None
    return result, len(actions) - prefix


class BudgetExceeded(RuntimeError):
    pass


class ModelFailure(RuntimeError):
    pass


def contract_messages(schema: type[BaseModel], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The exact messages sent to the model, including the output contract."""
    instruction = "Return ONLY one JSON object satisfying this schema. No markdown or private reasoning.\n" + canonical(
        schema.model_json_schema()
    )
    system_parts = [instruction, *(str(m["content"]) for m in messages if m["role"] == "system")]
    return [
        {"role": "system", "content": "\n\n".join(system_parts)},
        *(m for m in messages if m["role"] != "system"),
    ]


class Gateway:
    def __init__(self, config: ModelSettings, store: Store, client: httpx.AsyncClient, owner: str | None = None):
        self.config, self.store, self.client = config, store, client
        self.owner = owner
        self._lock = asyncio.Lock()
        self._counts: dict[str, tuple[int, str]] = {}

    @asynccontextmanager
    async def capacity(self, run_id: str):
        resource = "model:" + digest(self.config.base_url.rstrip("/"))
        owner = uid("request_")
        while not self.store.acquire_resource(
            resource, owner, self.config.max_concurrent_requests, self.config.timeout + 60
        ):
            self.check_budget(run_id, next_model=True)
            await asyncio.sleep(0.2)
        try:
            yield
        finally:
            self.store.release_resource(resource, owner)

    def check_budget(self, run_id: str, *, next_model: bool = False, next_tool: bool = False) -> None:
        if self.owner:
            self.store.assert_lease(run_id, self.owner)
        run = self.store.run(run_id)
        request = RunRequest.model_validate(run["request"])
        usage = self.store.usage(run_id)
        if next_model and usage["model_calls"] >= request.budget.max_model_calls:
            raise BudgetExceeded("Model call budget reached")
        if next_tool and usage["tool_calls"] >= request.budget.max_tool_calls:
            raise BudgetExceeded("Tool call budget reached")
        if request.budget.max_total_tokens is not None and (
            usage["total_tokens"] + usage["estimated_tokens"] >= request.budget.max_total_tokens
        ):
            raise BudgetExceeded("Total token budget reached")
        if run["stats"].get("active_seconds", 0) >= request.budget.max_seconds:
            raise BudgetExceeded("Active research time budget reached")
        if run["pause_requested"]:
            raise BudgetExceeded("Pause requested")

    def headers(self) -> dict[str, str]:
        key = os.environ.get(self.config.api_key_env, "")
        return {"Authorization": "Bearer " + key} if key else {}

    async def count(self, messages: list[dict[str, Any]]) -> tuple[int, str]:
        key = digest(messages)
        if key in self._counts:
            return self._counts[key]
        url = self.config.tokenize_url or self.config.base_url.removesuffix("/v1") + "/tokenize"
        try:
            response = await self.client.post(
                url,
                json={"model": self.config.model, "messages": messages, "add_generation_prompt": True},
                headers=self.headers(),
                timeout=8,
            )
            response.raise_for_status()
            value = response.json()
            count = value.get("count", len(value.get("tokens", [])))
            if not isinstance(count, int) or count <= 0:
                raise ValueError("Token counter returned no count")
            result = (count, "server_tokenizer")
        except (httpx.HTTPError, ValueError, TypeError):
            # UTF-8 bytes are deliberately conservative for an unknown tokenizer.
            result = (
                sum(len(str(m.get("content", "")).encode("utf-8")) + 32 for m in messages) + 128,
                "conservative_utf8_estimate",
            )
        if len(self._counts) >= 256:
            self._counts.clear()
        self._counts[key] = result
        return result

    async def ask(
        self,
        run_id: str,
        session_id: str,
        role: str,
        slot: str,
        schema: type[T],
        messages: list[dict[str, Any]],
        output_tokens: int | None = None,
        repair: bool = True,
    ) -> T:
        schema_json = schema.model_json_schema()
        request_messages = contract_messages(schema, messages)
        attempt = self.store.run(run_id)["cursor"].get("attempt", 0)
        call_id = f"{session_id}:model:{role}:{slot}:attempt{attempt}"
        previous = self.store.call(call_id)
        if previous:
            if previous["status"] == "succeeded":
                return schema.model_validate(self.store.get(previous["response_ref"])["parsed"])
            raise ModelFailure("Previous model call was " + previous["status"] + "; a new explicit attempt is required")
        async with self._lock, self.capacity(run_id):
            self.check_budget(run_id, next_model=True)
            budget = min(output_tokens or self.config.output_tokens, self.config.output_tokens)
            tokens, counter = await self.count(request_messages)
            self.check_budget(run_id, next_model=True)
            if tokens + budget + self.config.safety_tokens > self.config.context_window:
                raise ModelFailure("Context budget exceeded before model request")
            context_id = self.store.context(
                run_id,
                session_id,
                role,
                request_messages,
                {"input_estimate": tokens, "counter": counter, "output_reserve": budget},
            )
            request = {
                "context_id": context_id,
                "model": self.config.model,
                "max_tokens": budget,
                "token_reservation": tokens + budget,
                "schema_ref": self.store.put(schema_json),
                "extra_body": self.config.extra_body,
            }
            self.store.start_call(call_id, run_id, "model", role, request)
            self.store.event(
                run_id,
                "model.started",
                {
                    "role": role,
                    "context_id": context_id,
                    "call_id": call_id,
                    "input_tokens": tokens,
                    "counter": counter,
                },
                role,
            )
            started = time.monotonic()
            usage: dict[str, Any] = {"physical_requests": 1, "usage_unknown": True, "estimated_tokens": tokens + budget}
            content = ""
            try:
                body = {
                    "model": self.config.model,
                    "messages": request_messages,
                    "temperature": 0.25,
                    "max_tokens": budget,
                    "response_format": {"type": "json_object"},
                    **self.config.extra_body,
                }
                self.store.mark_dispatched(call_id)
                response = await asyncio.wait_for(
                    self.client.post(
                        self.config.base_url.rstrip("/") + "/chat/completions",
                        json=body,
                        headers=self.headers(),
                        timeout=self.config.timeout,
                    ),
                    timeout=self.config.timeout,
                )
                response.raise_for_status()
                payload = response.json()
                choice = payload["choices"][0]
                content = choice["message"].get("content") or ""
                if self.owner:
                    try:
                        self.store.assert_lease(run_id, self.owner)
                    except LeaseLost:
                        self.store.artifact(
                            run_id,
                            "late_model_response",
                            {"call_id": call_id, "content": content, "usage": payload.get("usage", {})},
                        )
                        raise
                source_usage = payload.get("usage", {})
                usage = {
                    "input_tokens": source_usage.get("prompt_tokens", 0),
                    "output_tokens": source_usage.get("completion_tokens", 0),
                    "total_tokens": source_usage.get("total_tokens", 0),
                    "physical_requests": 1,
                    "elapsed_seconds": time.monotonic() - started,
                    "finish_reason": choice.get("finish_reason"),
                    "usage_unknown": not bool(source_usage.get("total_tokens")),
                    "estimated_tokens": 0 if source_usage.get("total_tokens") else tokens + budget,
                }
                if choice.get("finish_reason") == "length":
                    raise ModelFailure("Model output was truncated; partial JSON is not accepted")
                result = schema.model_validate_json(content.strip().removeprefix("```json").removesuffix("```").strip())
                self.store.finish_call(
                    call_id,
                    "succeeded",
                    {"content": content, "parsed": result.model_dump(), "context_id": context_id},
                    usage=usage,
                )
                self.store.event(
                    run_id,
                    "model.completed",
                    {
                        "role": role,
                        "call_id": call_id,
                        "context_id": context_id,
                        "output_ref": self.store.put(result.model_dump()),
                        "usage": usage,
                    },
                    role,
                )
                return result
            except (ValidationError, ValueError) as exc:
                recovered = recover_complete_plan_prefix(schema, content) if not repair else None
                if recovered:
                    result, dropped = recovered
                    self.store.finish_call(
                        call_id,
                        "succeeded",
                        {
                            "content": content,
                            "parsed": result.model_dump(),
                            "context_id": context_id,
                            "contract_recovery": {"dropped_trailing_fragments": dropped},
                        },
                        usage=usage,
                    )
                    self.store.event(
                        run_id,
                        "model.completed",
                        {
                            "role": role,
                            "call_id": call_id,
                            "context_id": context_id,
                            "output_ref": self.store.put(result.model_dump()),
                            "usage": usage,
                            "contract_recovered": True,
                        },
                        role,
                    )
                    self.store.event(
                        run_id, "model.contract_recovered",
                        {"role": role, "call_id": call_id, "dropped_trailing_fragments": dropped}, role,
                    )
                    return result
                self.store.finish_call(call_id, "failed", {"content": content}, error=str(exc)[:2500], usage=usage)
                failure = str(exc)[:2200]
            except asyncio.CancelledError:
                self.store.cancel_call(call_id, {**usage, "elapsed_seconds": time.monotonic() - started})
                raise
            except LeaseLost:
                raise
            except Exception as exc:
                detail = str(exc)
                if isinstance(exc, httpx.HTTPStatusError):
                    try:
                        detail += ": " + str(exc.response.json().get("error", {}).get("message", ""))[:1000]
                    except ValueError:
                        pass
                status = (
                    "indeterminate"
                    if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException, httpx.NetworkError))
                    else "failed"
                )
                self.store.finish_call(
                    call_id,
                    status,
                    error=detail[:1600],
                    usage={**usage, "elapsed_seconds": time.monotonic() - started},
                )
                raise ModelFailure(f"{role}: {type(exc).__name__}: {detail[:1500]}") from exc
        if not repair:
            raise ModelFailure(role + " contract error: " + failure)
        fixed_messages = [
            *messages,
            {"role": "assistant", "content": content[:30000]},
            {"role": "user", "content": "Fix only the JSON contract errors. Preserve evidence and intent.\n" + failure},
        ]
        return await self.ask(
            run_id, session_id, role, slot + "_format_repair", schema, fixed_messages, output_tokens, repair=False
        )

    async def health(self) -> dict[str, Any]:
        try:
            response = await self.client.get(
                self.config.base_url.rstrip("/") + "/models", headers=self.headers(), timeout=15
            )
            response.raise_for_status()
            models = [row.get("id") for row in response.json().get("data", [])]
            return {"available": self.config.model in models, "models": models, "model": self.config.model}
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            return {"available": False, "model": self.config.model, "error": str(exc)[:500]}
