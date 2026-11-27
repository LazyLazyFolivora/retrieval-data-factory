from __future__ import annotations

import asyncio
import logging

import httpx
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from .contracts import uid
from .engine import Engine
from .model import BudgetExceeded, Gateway
from .production import Production
from .settings import Settings, load_settings
from .sources.registry import Registry
from .store import LeaseLost, Store

logger = logging.getLogger(__name__)


class Worker:
    def __init__(
        self, settings: Settings, store: Store, client: httpx.AsyncClient,
        reload_config: bool = False, source_client: httpx.AsyncClient | None = None,
    ):
        self.settings, self.store, self.client = settings, store, client
        self.source_client = source_client or client
        self.gateway = Gateway(settings.model, store, client)
        self.registry = Registry(settings, store, client, proxy_client=self.source_client)
        self.stopping = asyncio.Event()
        self.reload_config = reload_config

    async def heartbeat(self, run_id: str, owner: str, processing: asyncio.Task, lease_lost: asyncio.Event) -> None:
        while not processing.done():
            await asyncio.sleep(8)
            if not self.store.heartbeat(run_id, owner):
                lease_lost.set()
                processing.cancel()
                return

    async def serve(self) -> None:
        while not self.stopping.is_set():
            if self.reload_config:
                latest = load_settings()
                if latest.workspace_path != self.settings.workspace_path or latest.database != self.settings.database:
                    raise RuntimeError("Storage configuration changed; restart worker")
                self.settings = latest
            owner = uid("lease_")
            try:
                self.store.recover_expired()
                Production(self.store, self.settings).tick()
                run = self.store.claim(owner)
            except (OperationalError, PoolTimeout):
                logger.warning("Database temporarily unavailable; worker will reconnect")
                await asyncio.sleep(3)
                continue
            if run is None:
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=0.75)
                except asyncio.TimeoutError:
                    pass
                continue
            engine = Engine(
                self.store,
                Gateway(self.settings.model, self.store, self.client, owner),
                Registry(self.settings, self.store, self.client, owner, proxy_client=self.source_client),
                owner,
            )
            processing = asyncio.create_task(
                Production(self.store, self.settings).select_scopes(run["id"], engine.gateway, engine.registry, owner)
                if run["phase"] == "select_scopes"
                else engine.process(run["id"])
            )
            lease_lost = asyncio.Event()
            heartbeat = asyncio.create_task(self.heartbeat(run["id"], owner, processing, lease_lost))
            try:
                await processing
            except BudgetExceeded as exc:
                current = self.store.run(run["id"])
                status = "paused" if current["pause_requested"] else "budget_exhausted"
                try:
                    self.store.worker_update(run["id"], owner, status=status, error=str(exc))
                except LeaseLost:
                    pass
                self.store.event(run["id"], "run." + status, {"reason": str(exc), "usage": self.store.usage(run["id"])})
            except Exception as exc:
                if not isinstance(exc, LeaseLost):
                    logger.exception("Run %s failed", run["id"])
                    try:
                        self.store.worker_update(
                            run["id"], owner, status="failed", error=type(exc).__name__ + ": " + str(exc)[:2000]
                        )
                    except LeaseLost:
                        pass
                    self.store.event(run["id"], "run.failed", {"error": type(exc).__name__, "message": str(exc)[:2000]})
            except asyncio.CancelledError:
                try:
                    self.store.worker_update(
                        run["id"], owner, status="paused", error="Worker stopped; resume explicitly"
                    )
                except LeaseLost:
                    pass
                if not lease_lost.is_set():
                    raise
            finally:
                self.store.interrupt_calls(run["id"], owner)
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                self.store.release(run["id"], owner)

    async def stop(self) -> None:
        self.stopping.set()


class WorkerPool:
    def __init__(
        self, settings: Settings, store: Store, client: httpx.AsyncClient,
        reload_config: bool = False, source_client: httpx.AsyncClient | None = None,
    ):
        self.workers = [
            Worker(settings, store, client, reload_config, source_client)
            for _ in range(settings.worker_concurrency)
        ]

    async def serve(self) -> None:
        tasks = [asyncio.create_task(worker.serve()) for worker in self.workers]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stop(self) -> None:
        for worker in self.workers:
            await worker.stop()
