"""Opt-in tests against the real ClickUp API, confined to a scratch space.

Run: uv run pytest -m live -s
Needs CLICKUP_API_KEY (or a .env file in the repo root, or CLICKUP_ENV_FILE). The scratch space is created if
missing and left in place; remove it with scripts/cleanup_test.py --yes.
"""

import os
import time
from pathlib import Path

import pytest

from clickup_sync.api.client import ClickUpClient
from clickup_sync.config import Config, SpaceConfig, load_env_file
from clickup_sync.engine import Engine
from clickup_sync.naming import sanitize
from clickup_sync.state.db import StateDB

pytestmark = pytest.mark.live
SCRATCH = "zz-clickup-sync-test"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    load_env_file(os.environ.get("CLICKUP_ENV_FILE", ROOT / ".env"))
    token = os.environ.get("CLICKUP_API_KEY")
    if not token:
        pytest.skip("no CLICKUP_API_KEY")
    client = ClickUpClient(token)
    team = str(client.teams()[0]["id"])
    space = next((s for s in client.spaces(team) if s["name"] == SCRATCH), None)
    if space is None:
        space = client.request("POST", f"team/{team}/space", json={"name": SCRATCH, "multiple_assignees": True, "features": {"due_dates": {"enabled": True, "start_date": True}, "tags": {"enabled": True}, "priorities": {"enabled": True}, "checklists": {"enabled": True}}})
    run = time.strftime("%H%M%S")
    lst = client.request("POST", f"space/{space['id']}/list", json={"name": f"[cs-test] run {run}"})
    tmp = tmp_path_factory.mktemp("live")
    cfg = Config(
        vault_path=tmp / "vault", state_path=tmp / "state.sqlite", workspace_id=team,
        spaces=[SpaceConfig(id=space["id"], name=SCRATCH, mode="two_way")],
    )
    eng = Engine(cfg, client, StateDB(cfg.state_path))
    yield client, team, space, lst, eng, cfg
    if not os.environ.get("KEEP_LIVE"):
        for l in client.folderless_lists(space["id"]):
            if l["name"].startswith("[cs-test]"):
                client.request("DELETE", f"list/{l['id']}")


def _items(t: dict) -> dict:
    out = {}

    def walk(items):
        for i in items:
            out[i["name"]] = i["resolved"]
            walk([c for c in i.get("children") or [] if isinstance(c, dict)])

    for c in t["checklists"]:
        walk(c["items"])
    return out


def _later(p: Path, text: str) -> None:
    p.write_text(text)
    t = time.time() + 5
    os.utime(p, (t, t))


def test_roundtrip(live):
    client, team, space, lst, eng, cfg = live
    eng.run_pass()
    ldir = cfg.vault_path / SCRATCH / sanitize(lst["name"])
    assert ldir.is_dir(), list((cfg.vault_path / SCRATCH).iterdir())
    md = (
        "Intro paragraph with **bold**, *italic*, `code` and a [link](https://example.com).\n\n"
        "- bullet one\n- bullet two\n  - nested\n\n1. first\n2. second\n\n> quote\n\n"
        "```\ncode block\n```\n\n## Checklist\n- [ ] alpha\n  - [x] alpha child\n- [x] beta\n"
    )
    (ldir / "Blocker.md").write_text("---\nstatus: to do\n---\n")
    (ldir / "Main task.md").write_text(
        "---\nstatus: complete\npriority: high\ntags: [cs-test]\ndue: 2026-12-24\nstart: 2026-12-20T09:30\n"
        'blocked_by: ["[[Blocker]]"]\n---\n' + md
    )
    (ldir / "Sub task.md").write_text('---\nparent: "[[Main task]]"\n---\n')
    att = ldir / "_attachments" / "Main task"
    att.mkdir(parents=True)
    (att / "hello.txt").write_text("hello from clickup-sync\n")
    eng.run_pass()
    note = (ldir / "Main task.md").read_text()
    tid = [l.split(": ")[1] for l in note.splitlines() if l.startswith("clickup_id:")][0]
    t = client.task(tid)
    print("\nREMOTE markdown:\n" + (t.get("markdown_description") or ""))
    assert t["status"]["status"] == "complete"
    assert t["priority"]["priority"] == "high"
    assert [x["name"] for x in t["tags"]] == ["cs-test"]
    import datetime as dt
    st = dt.datetime.fromtimestamp(int(t["start_date"]) / 1000, eng.ctx.tz)
    assert (st.hour, st.minute) == (9, 30), st
    assert len(t["dependencies"]) == 1
    items = _items(t)
    assert items == {"alpha": False, "alpha child": True, "beta": True}, items
    assert [a["title"] for a in t.get("attachments") or []] == ["hello.txt"]
    sub = [x for x in client.iter_list_tasks(lst["id"]) if x["name"] == "Sub task"][0]
    assert sub["parent"] == tid
    # second pass: nothing to do
    n = client.request_count
    before = {p: p.read_bytes() for p in ldir.rglob("*.md")}
    stats = eng.run_pass()
    assert not stats, stats
    assert {p: p.read_bytes() for p in ldir.rglob("*.md")} == before
    print(f"idle pass used {client.request_count - n} requests")

    # remote edit -> pull
    client.request("PUT", f"task/{tid}", json={"priority": 4, "name": "Main task renamed"})
    client.request("POST", f"task/{tid}/tag/second")
    eng.run_pass()
    newp = ldir / "Main task renamed.md"
    assert newp.exists() and not (ldir / "Main task.md").exists()
    text = newp.read_text()
    assert "priority: low" in text and "second" in text
    assert '"[[Main task renamed]]"' in (ldir / "Sub task.md").read_text()
    assert (ldir / "_attachments" / "Main task renamed" / "hello.txt").exists()

    # local edit -> push (checklist tick + description edit)
    _later(newp, text.replace("- [ ] alpha", "- [x] alpha").replace("Intro paragraph", "Edited intro"))
    eng.run_pass()
    t = client.task(tid)
    items = _items(t)
    assert items["alpha"] is True
    assert "Edited intro" in t["markdown_description"]
    stats = eng.run_pass()
    assert not stats, stats


def test_docs(live):
    client, team, space, lst, eng, cfg = live
    ddir = cfg.vault_path / SCRATCH / "Docs" / "cs-test Doc"
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / "Page one.md").write_text("Hello **doc**.\n\n- a\n- b\n")
    eng.run_pass()
    text = (ddir / "Page one.md").read_text()
    assert "clickup_page_id:" in text, text
    stats = eng.run_pass()
    assert not stats.get("pages pushed"), stats


def test_move_between_lists(live):
    client, team, space, lst, eng, cfg = live
    other = client.request("POST", f"space/{space['id']}/list", json={"name": f"{lst['name']} B"})
    eng.run_pass()
    src = cfg.vault_path / SCRATCH / sanitize(lst["name"])
    dst = cfg.vault_path / SCRATCH / sanitize(other["name"])
    (src / "Mover.md").write_text("move me\n")
    eng.run_pass()
    tid = [l.split(": ")[1] for l in (src / "Mover.md").read_text().splitlines() if l.startswith("clickup_id:")][0]
    (src / "Mover.md").rename(dst / "Mover.md")
    eng.run_pass()
    assert client.task(tid)["list"]["id"] == other["id"]
    stats = eng.run_pass()
    assert not stats, stats


def test_archive_and_delete(live):
    client, team, space, lst, eng, cfg = live
    eng.run_pass()
    ldir = cfg.vault_path / SCRATCH / sanitize(lst["name"])
    (ldir / "_archive").mkdir()
    (ldir / "_archive" / "Shelve me.md").write_text("shelved\n")
    (ldir / "Delete me.md").write_text("bye\n")
    eng.run_pass()
    ids = {}
    for n, d in (("Shelve me", ldir / "_archive"), ("Delete me", ldir)):
        ids[n] = [l.split(": ")[1] for l in (d / f"{n}.md").read_text().splitlines() if l.startswith("clickup_id:")][0]
    assert client.task(ids["Shelve me"])["archived"] is True
    client.request("PUT", f"task/{ids['Shelve me']}", json={"archived": False})
    (ldir / "Delete me.md").unlink()
    eng.run_pass()
    assert (ldir / "Shelve me.md").exists() and not (ldir / "_archive").exists()
    assert "[[Shelve me]]" in (ldir / "_INDEX.md").read_text()
    with pytest.raises(Exception):
        client.task(ids["Delete me"])
    stats = eng.run_pass()
    assert not stats, stats


def test_list_description_and_index(live):
    client, team, space, lst, eng, cfg = live
    eng.run_pass()
    ldir = cfg.vault_path / SCRATCH / sanitize(lst["name"])
    ln = ldir / f"{ldir.name}.md"
    ln.write_text(ln.read_text() + "Description from the vault.\n")
    (ldir / "Indexed task.md").write_text("x\n")
    eng.run_pass()
    assert "Description from the vault." in (client.list(lst["id"]).get("content") or "")
    assert "[[Indexed task]]" in (ldir / "_INDEX.md").read_text()
    client.request("PUT", f"list/{lst['id']}", json={"name": lst["name"], "markdown_content": "Description from ClickUp."})
    eng.run_pass()
    assert ln.read_text().endswith("---\nDescription from ClickUp.\n")
    stats = eng.run_pass()
    assert not stats, stats
