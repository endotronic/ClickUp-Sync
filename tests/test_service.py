import hashlib
import hmac
import json

from starlette.testclient import TestClient

from clickup_sync.api.client import ClickUpClient
from clickup_sync.config import Config
from clickup_sync.engine import Engine
from clickup_sync.service import Service, build_app
from clickup_sync.state.db import StateDB

from fake_clickup import TEAM, FakeClickUp


def make_service(tmp_path):
    fake = FakeClickUp()
    sid = fake.add_space("S")
    lid = fake.add_list(sid, "L")
    tid = fake.add_task(lid, "T")
    cfg = Config(vault_path=tmp_path / "v", state_path=tmp_path / "s.sqlite", workspace_id=TEAM, timezone="UTC")
    client = ClickUpClient("tok", transport=fake.transport())
    eng = Engine(cfg, client, StateDB(cfg.state_path))
    return fake, tid, Service(cfg, client, eng)


def test_endpoints_and_signature(tmp_path):
    fake, tid, svc = make_service(tmp_path)
    svc.webhook_secret = "s3cret"
    app = TestClient(build_app(svc))
    assert app.get("/status", params={"format": "json"}).json()["deletion_hold"] is False
    body = json.dumps({"event": "taskUpdated", "task_id": tid}).encode()
    assert app.post("/webhook", content=body, headers={"X-Signature": "nope"}).status_code == 401
    sig = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert app.post("/webhook", content=body, headers={"X-Signature": sig}).status_code == 200
    assert svc.q.get_nowait() == ("remote", tid)
    assert app.post("/admin/resync").status_code == 200


def test_full_then_incremental(tmp_path):
    fake, tid, svc = make_service(tmp_path)
    svc._full()
    note = tmp_path / "v/S/L/T.md"
    assert note.exists()
    fake._apply(fake.tasks[tid], {"priority": 2})
    tree = svc._incremental_tree(set())
    svc.engine.run_pass(tree=tree)
    assert "priority: high" in note.read_text()


def test_incremental_after_local_list_creation(tmp_path):
    fake, tid, svc = make_service(tmp_path)
    svc._full()
    d = tmp_path / "v/S/New list"
    d.mkdir()
    (d / "Task A.md").write_text("hello\n")
    svc.engine.run_pass(tree=svc._incremental_tree(set()))
    n = len(fake.calls)
    svc.engine.run_pass(tree=svc._incremental_tree(set()))
    assert [l["name"] for l in fake.lists.values()].count("New list") == 1
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_deleting_a_list_folder_does_not_churn_between_full_scans(tmp_path):
    fake, tid, svc = make_service(tmp_path)
    svc._full()
    import shutil
    shutil.rmtree(tmp_path / "v/S/L")
    svc.engine.run_pass(tree=svc._incremental_tree(set()))
    assert not fake.lists
    n = len(fake.calls)
    svc.engine.run_pass(tree=svc._incremental_tree(set()))
    assert not (tmp_path / "v/S/L").exists()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]
