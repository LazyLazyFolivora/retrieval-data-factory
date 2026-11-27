from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass

from ..settings import SourceSettings
from .base import SourceError, Transport


def keys(config: SourceSettings) -> list[str]:
    values = [part.strip() for part in os.environ.get("TAVILY_API_KEYS", "").split(",")]
    names = config.extra.get("api_key_envs", [])
    if isinstance(names, list):
        values.extend(os.environ.get(name, "").strip() for name in names if isinstance(name, str))
    values.append(os.environ.get(config.api_key_env or "TAVILY_API_KEY", "").strip())
    return list(dict.fromkeys(value for value in values if value))


def _exhausted(usage: dict) -> bool:
    key = usage.get("key") or {}
    account = usage.get("account") or {}
    if not isinstance(key, dict) or not isinstance(account, dict):
        return False
    key_limit = key.get("limit")
    if isinstance(key_limit, (int, float)) and key_limit > 0 and key.get("usage", 0) >= key_limit:
        return True
    plan_limit = account.get("plan_limit")
    if isinstance(plan_limit, (int, float)) and plan_limit > 0 and account.get("plan_usage", 0) >= plan_limit:
        paygo_limit = account.get("paygo_limit", 0)
        return not isinstance(paygo_limit, (int, float)) or account.get("paygo_usage", 0) >= paygo_limit
    return False


def _http_code(exc: SourceError) -> int | None:
    match = re.search(r"HTTP (\d{3})", str(exc))
    return int(match.group(1)) if match else None


@dataclass
class KeyState:
    checked_at: float = 0
    available: bool = True
    retry_at: float = 0


class TavilyKeyPool:
    def __init__(self) -> None:
        self._states: dict[str, KeyState] = {}
        self._cursor = 0

    async def search(self, config: SourceSettings, transport: Transport, body: dict) -> dict:
        available_keys = keys(config)
        if not available_keys:
            raise SourceError("Tavily search API key is not configured", "unavailable")
        # Every probe and search remains an audited physical request.
        transport.max_requests = max(getattr(transport, "max_requests", 12), 2 * len(available_keys) + 1)
        start = self._cursor % len(available_keys)
        self._cursor += 1
        reasons: list[str] = []
        for offset in range(len(available_keys)):
            key = available_keys[(start + offset) % len(available_keys)]
            fingerprint = hashlib.sha256(key.encode()).hexdigest()
            state = self._states.setdefault(fingerprint, KeyState())
            now = time.monotonic()
            if now < state.retry_at:
                reasons.append("key cooling down")
                continue
            headers = {"Authorization": f"Bearer {key}"}
            if now - state.checked_at >= 60:
                try:
                    _, usage = await transport.request("GET", "https://api.tavily.com/usage", headers=headers)
                except SourceError as exc:
                    code = _http_code(exc)
                    if code in {401, 403, 429, 432, 433}:
                        state.retry_at = now + (3600 if code in {401, 403} else 60)
                        reasons.append(f"usage HTTP {code}")
                        continue
                    raise
                if not isinstance(usage, dict):
                    raise SourceError("Tavily usage endpoint returned invalid JSON", "unavailable")
                state.checked_at = now
                state.available = not _exhausted(usage)
            if not state.available:
                # Recheck regularly: monthly credits reset without a service restart.
                state.retry_at = now + 60
                reasons.append("monthly credits exhausted")
                continue
            try:
                _, payload = await transport.request(
                    "POST", config.base_url or "https://api.tavily.com/search",
                    json_body=body, headers={**headers, "Content-Type": "application/json"},
                )
                return payload
            except SourceError as exc:
                code = _http_code(exc)
                if code in {401, 403, 429, 432, 433}:
                    state.retry_at = now + (3600 if code in {401, 403} else 60)
                    if code in {432, 433}:
                        state.available = False
                        state.checked_at = 0
                    reasons.append(f"search HTTP {code}")
                    continue
                raise
        raise SourceError("No Tavily key available: " + ", ".join(sorted(set(reasons))), "unavailable")


POOL = TavilyKeyPool()
