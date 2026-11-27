from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import httpx
import uvicorn

from .app import create_app
from .contracts import RunRequest
from .settings import load_settings
from .store import Store
from .worker import WorkerPool


async def worker_main() -> None:
    settings = load_settings()
    async with httpx.AsyncClient(
        trust_env=False, headers={"User-Agent": "RetrievalDataFactory/0.1"}
    ) as client, httpx.AsyncClient(
        trust_env=False, proxy=settings.source_proxy or None,
        headers={"User-Agent": "RetrievalDataFactory/0.1"},
    ) as source_client:
        store = Store(settings.workspace_path, settings.database)
        try:
            await WorkerPool(settings, store, client, reload_config=True, source_client=source_client).serve()
        finally:
            store.close()


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser(description="Autonomous retrieval-training data factory")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Start the FastAPI backend")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8876)
    commands.add_parser("worker", help="Start a standalone generation worker")
    submit = commands.add_parser("submit", help="Queue a research scope in the configured workspace")
    submit.add_argument("scope")
    submit.add_argument("--count", type=int, default=3)
    commands.add_parser("status", help="Print recent runs")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "serve":
        asyncio.run(uvicorn.Server(uvicorn.Config(create_app(), host=args.host, port=args.port)).serve())
    elif args.command == "worker":
        asyncio.run(worker_main())
    elif args.command == "submit":
        settings = load_settings()
        print(
            json.dumps(
                Store(settings.workspace_path, settings.database).create_run(
                    RunRequest(research_scope=args.scope, target_count=args.count)
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.command == "status":
        for row in Store(load_settings().workspace_path, load_settings().database).runs():
            print(row["id"], row["status"], row["phase"], row["research_scope"][:100])


if __name__ == "__main__":
    main()
