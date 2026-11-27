from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from ..store import LeaseLost, Store


class SourceError(RuntimeError):
    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status


def sensitive_key(name: str) -> bool:
    return any(part in name.casefold() for part in ("key", "token", "password", "secret", "authorization"))


def safe_url(url: str) -> str:
    parsed = urlparse(url)
    query = urlencode(
        [
            (key, "[REDACTED]" if sensitive_key(key) else value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    )
    host = parsed.netloc.rsplit("@", 1)[-1]
    return urlunparse(parsed._replace(netloc=host, query=query))


class Transport:
    def __init__(
        self,
        client: httpx.AsyncClient,
        store: Store,
        run_id: str | None,
        execution_id: str,
        guard: Callable[[], None] | None = None,
    ):
        self.client, self.store, self.run_id = client, store, run_id
        self.execution_id = execution_id
        self.count = 0
        self.max_requests = 12
        self.raw_refs: list[str] = []
        self.guard = guard

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        headers: dict | None = None,
        public_url: bool = False,
        max_bytes: int = 5000000,
    ) -> tuple[str, Any]:
        if public_url:
            await check_public_url(url)
        if self.guard:
            self.guard()
        self.count += 1
        if self.count > self.max_requests:
            raise SourceError("Source exceeded physical request limit")
        call_id = f"{self.execution_id}:http:{self.count}"
        safe_params = {k: "[REDACTED]" if sensitive_key(k) else v for k, v in (params or {}).items()}
        secrets = [
            str(value)
            for key, value in [*(params or {}).items(), *parse_qsl(urlparse(url).query), *(headers or {}).items()]
            if sensitive_key(key) and value
        ]
        secrets.extend(value[7:] for value in secrets if value.startswith("Bearer ") and len(value) > 15)

        def redact(text: str) -> str:
            for secret in secrets:
                text = text.replace(secret, "[REDACTED]")
            return text

        request = {"method": method, "url": safe_url(url), "params": safe_params, "json": json_body}
        if self.run_id:
            previous = self.store.call(call_id)
            if previous:
                if previous["status"] == "succeeded":
                    saved = self.store.get(previous["response_ref"])
                    self.raw_refs.append(previous["response_ref"])
                    return saved["text"], saved.get("json")
                raise SourceError("Previous physical request is not reusable: " + previous["status"], "indeterminate")
            self.store.start_call(call_id, self.run_id, "http", "source", request)
        started = time.monotonic()
        sent = False
        try:
            host = (urlparse(url).hostname or "").lower()
            interval = 0.4 if host == "ncbi.nlm.nih.gov" or host.endswith(".ncbi.nlm.nih.gov") else 0.1
            await asyncio.sleep(self.store.pace_request(host, interval))
            if self.guard:
                self.guard()
            sent = True
            if self.run_id:
                self.store.mark_dispatched(call_id)
            async with self.client.stream(
                method, url, params=params, json=json_body, headers=headers, follow_redirects=False, timeout=45
            ) as response:
                if response.is_redirect:
                    raise SourceError("Redirect returned; use the canonical source URL", "unavailable")
                if response.status_code == 404:
                    raise SourceError("Source record not found", "empty")
                if response.status_code in {401, 403, 429, 432, 433, 503}:
                    raise SourceError(f"Source unavailable (HTTP {response.status_code})", "unavailable")
                response.raise_for_status()
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise SourceError("Source response exceeds bounded download size", "unavailable")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                text = redact(raw.decode(response.encoding or "utf-8", errors="replace"))
            try:
                import json

                parsed = json.loads(text)
            except ValueError:
                parsed = None
            saved = {
                "url": safe_url(str(response.url)),
                "status_code": response.status_code,
                "text": text,
                "json": parsed,
            }
            key = self.store.put(saved)
            self.raw_refs.append(key)
            if self.run_id:
                self.store.finish_call(
                    call_id,
                    "succeeded",
                    saved,
                    usage={"physical_requests": 1, "elapsed_seconds": time.monotonic() - started},
                )
            return text, parsed
        except (asyncio.CancelledError, LeaseLost):
            if self.run_id:
                self.store.cancel_call(
                    call_id, {"physical_requests": int(sent), "elapsed_seconds": time.monotonic() - started}, sent=sent
                )
            raise
        except Exception as exc:
            detail = redact(str(exc))
            if isinstance(exc, httpx.HTTPError) and getattr(exc, "request", None):
                detail = detail.replace(str(exc.request.url), safe_url(str(exc.request.url)))
            if self.run_id:
                state = (
                    "indeterminate"
                    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
                    else getattr(exc, "status", "failed")
                )
                self.store.finish_call(
                    call_id,
                    state,
                    error=detail[:1000],
                    usage={"physical_requests": 1, "elapsed_seconds": time.monotonic() - started},
                )
            if isinstance(exc, SourceError):
                raise SourceError(detail[:1000], exc.status) from exc
            raise SourceError(
                detail[:1000],
                "indeterminate" if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)) else "failed",
            ) from exc

    async def get_json(self, url: str, params: dict | None = None, headers: dict | None = None) -> Any:
        _, value = await self.request("GET", url, params=params, headers=headers)
        if value is None:
            raise SourceError("Source did not return JSON")
        return value


async def check_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise SourceError("Only public HTTP(S) document URLs are supported", "unavailable")
    try:
        addresses = await asyncio.to_thread(
            socket.getaddrinfo, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        )
    except OSError as exc:
        raise SourceError("Document host cannot be resolved", "unavailable") from exc
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise SourceError("Document URL must resolve to a public address", "unavailable")


def auth_headers(env_name: str) -> dict[str, str]:
    value = os.environ.get(env_name, "") if env_name else ""
    return {"Authorization": "Bearer " + value} if value else {}


def limit(args: dict[str, Any], maximum: int = 20) -> int:
    return max(1, min(int(args.get("limit", 8)), maximum))


def query_text(args: dict[str, Any]) -> str:
    query = args.get("query", args.get("term", args.get("name", "")))
    if isinstance(query, dict):
        terms = query.get("terms", [])
        if not isinstance(terms, list):
            raise SourceError("query.terms must be a list")
        operator = " OR " if query.get("operator") == "OR" else " AND "
        query = operator.join(str(t) for t in terms)
    if not isinstance(query, str) or not query.strip():
        raise SourceError("A nonempty query/name is required")
    return query.strip()[:3000]
