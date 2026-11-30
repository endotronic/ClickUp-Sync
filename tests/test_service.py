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


def _webhook_service(tmp_path, url="https://sync.example.com/webhooks/clickup"):
    fake, tid, svc = make_service(tmp_path)
    svc.cfg.changes.webhooks_enabled = True
    svc.cfg.changes.public_url = url
    return fake, tid, svc


def test_webhook_registration_lifecycle(tmp_path):
    fake, tid, svc = _webhook_service(tmp_path)
    fake.webhooks["other"] = {"id": "other", "endpoint": "https://elsewhere.example/hook", "events": ["*"], "health": {"status": "active"}}
    svc.setup_webhook()
    mine = [w for w in fake.webhooks.values() if w["endpoint"] == svc.cfg.changes.public_url]
    assert len(mine) == 1 and svc.webhook_secret == mine[0]["secret"]
    first = mine[0]["id"]
    # restart: reuses it
    svc.setup_webhook()
    assert [w["id"] for w in fake.webhooks.values() if w["endpoint"] == svc.cfg.changes.public_url] == [first]
    # ClickUp suspends it -> replaced
    fake.webhooks[first]["health"] = {"status": "suspended", "fail_count": 100}
    svc.setup_webhook()
    mine = [w for w in fake.webhooks.values() if w["endpoint"] == svc.cfg.changes.public_url]
    assert len(mine) == 1 and mine[0]["id"] != first
    # state lost (secret unknown) -> replaced, not duplicated
    svc.engine.db.kv_set("webhook", {})
    svc.setup_webhook()
    assert len([w for w in fake.webhooks.values() if w["endpoint"] == svc.cfg.changes.public_url]) == 1
    # never touches other endpoints
    assert "other" in fake.webhooks


def test_webhook_path_and_delivery(tmp_path):
    fake, tid, svc = _webhook_service(tmp_path)
    svc.setup_webhook()
    app = TestClient(build_app(svc))
    body = json.dumps({"event": "taskStatusUpdated", "task_id": tid, "webhook_id": svc.webhook_id}).encode()
    sig = hmac.new(svc.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    assert app.post("/webhook", content=body, headers={"X-Signature": sig}).status_code in (404, 405)
    assert app.post("/webhooks/clickup", content=body, headers={"X-Signature": sig}).status_code == 200
    assert svc.q.get_nowait() == ("remote", tid)
    st = app.get("/status", params={"format": "json"}).json()["webhook"]
    assert st["deliveries"] == 1 and st["id"] == svc.webhook_id


def test_webhook_delete_event_removes_note(tmp_path):
    fake, tid, svc = make_service(tmp_path)
    svc._full()
    note = tmp_path / "v/S/L/T.md"
    assert note.exists()
    del fake.tasks[tid]
    svc.engine.run_pass(tree=svc._incremental_tree({tid}))
    assert not note.exists()
