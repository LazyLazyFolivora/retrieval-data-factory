import asyncio
import sys
from uuid import uuid4

import psycopg
import pytest
from factory.settings import load_settings
from factory.store import Store
from psycopg import sql


@pytest.fixture(scope="session")
def event_loop_policy():
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture
def store(tmp_path):
    settings = load_settings()
    schema = "rdf_test_" + uuid4().hex[:16]
    config = settings.database.model_copy(update={"schema_name": schema})
    value = Store(tmp_path, config)
    yield value
    value.close()
    assert schema.startswith("rdf_test_") and len(schema) == 25
    with psycopg.connect(config.url, autocommit=True) as db:
        for name in (schema, schema + "_checkpoints"):
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))
