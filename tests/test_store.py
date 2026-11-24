import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from factory.contracts import RunRequest
from factory.store import LeaseLost, RecordConflict


def test_claim_is_exclusive_and_lease_fenced(store):
    run = store.create_run(RunRequest(research_scope="test exclusive claims"))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(store.claim, ["worker-a", "worker-b"]))
    claimed = [r for r in results if r]
    assert len(claimed) == 1
    owner = claimed[0]["lease_owner"]
    with pytest.raises(LeaseLost):
        store.worker_update(run["id"], "other-worker", cursor={"bad": True})
    store.update_run(run["id"], lease_until=time.time() - 1)
    with pytest.raises(LeaseLost):
        store.worker_update(run["id"], owner, cursor={"bad": True})


def test_expired_requests_are_uncertain_and_require_resume(store):
    run = store.create_run(RunRequest(research_scope="test expired run"))
    store.claim("worker")
    store.start_call("call", run["id"], "model", "research", {"x": 1})
    store.update_run(run["id"], lease_until=time.time() - 1)
    assert store.recover_expired() == 1
    assert store.call("call")["status"] == "indeterminate"
    assert store.run(run["id"])["status"] == "paused"
    assert store.claim("next-worker") is None


def test_call_identity_and_terminal_result_are_immutable(store):
    run = store.create_run(RunRequest(research_scope="test call identity"))
    store.start_call("call", run["id"], "tool", "session", {"x": 1})
    with pytest.raises(RecordConflict):
        store.start_call("call", run["id"], "tool", "session", {"x": 2})
    store.finish_call("call", "succeeded", {"records": [1]})
    store.finish_call("call", "succeeded", {"records": [1]})
    with pytest.raises(RecordConflict):
        store.finish_call("call", "failed", error="late completion")
    assert store.call("call")["status"] == "succeeded"


def test_special_jobs_are_atomic_and_blobs_deduplicate(store):
    probe = store.create_run(RunRequest(research_scope="source probe task"), status="checking", phase="source_check")
    assert store.claim("worker") is None
    job = store.create_run(
        RunRequest(research_scope="translation task"),
        phase="translate",
        cursor={"sample_id": "s", "translation_only": True},
    )
    assert store.claim("worker")["cursor"]["sample_id"] == "s"
    assert store.run(job["id"])["phase"] == "translate"
    assert store.put({"same": 1}) == store.put({"same": 1})
    assert store.events(probe["id"])[0]["kind"] == "run.created"


def test_transaction_rollback(store):
    run = store.create_run(RunRequest(research_scope="transaction rollback"))
    with pytest.raises(RuntimeError), store.connect() as db:
        db.execute("UPDATE runs SET status='failed' WHERE id=%s", (run["id"],))
        raise RuntimeError("interrupted")
    assert store.run(run["id"])["status"] == "queued"
