from pathlib import Path

import pytest

from clickup_sync.api.client import ClickUpClient
from clickup_sync.config import Config
from clickup_sync.engine import Engine
from clickup_sync.outline import parse_outline, run_outline, split_links
from clickup_sync.state.db import StateDB

from fake_clickup import TEAM, FakeClickUp

OUTLINE = """Instructions for whoever runs this; prose is ignored.

- Garden
\t- Plant tomatoes
\t- Water the beds
- Workshop
\t- Build a workbench
\t\t- Buy lumber
\t\t- Cut the legs
\t- Tools
\t\t- Sort the toolbox by size [[Example notes]] Donate what is left over.
\t\t- Sharpen chisels
- Kitchen
- Photos / videos
\t- Copy the card to the archive drive
"""


def test_parse_and_links():
    items = parse_outline(OUTLINE)
    assert [i.text for i in items] == ["Garden", "Workshop", "Kitchen", "Photos / videos"]
    assert [c.text for c in items[1].children[0].children] == ["Buy lumber", "Cut the legs"]
    name, links = split_links("Sort the toolbox by size [[Example notes]] Donate what is left over.")
    assert name == "Sort the toolbox by size. Donate what is left over."
    assert links == [("note", "Example notes")]
    assert split_links("Read [the docs](https://example.com/x) today") == ("Read the docs today", [("url", "https://example.com/x")])


@pytest.fixture
def setup(tmp_path):
    fake = FakeClickUp()
    sid = fake.add_space("Home")
    vault = tmp_path / "vault"
    cfg = Config(vault_path=vault, state_path=tmp_path / "s.sqlite", workspace_id=TEAM, timezone="UTC")
    eng = Engine(cfg, ClickUpClient("tok", transport=fake.transport()), StateDB(cfg.state_path))
    eng.run_pass()
    seed = vault / "Seed"
    seed.mkdir()
    (seed / "Example notes.md").write_text("---\ntype: knowledge\n---\nThings found in the garage:\n\n- old paint\n- spare screws\n")
    (seed / "Seed.md").write_text(OUTLINE)
    return fake, sid, vault, cfg, eng


def _run(cfg, vault, outline=None):
    if outline is not None:
        (vault / "Seed/Seed.md").write_text(outline)
    return run_outline(cfg, str(vault / "Seed/Seed.md"), "Home", priority="normal", assignee="Test User", fetch=lambda u: "fetched")


def _ordered(fake, list_name):
    return [
        t["name"]
        for t in sorted(fake.tasks.values(), key=lambda t: float(t["orderindex"]))
        if fake.lists[t["list"]["id"]]["name"] == list_name
    ]


def test_outline_to_clickup_in_order_and_idempotent(setup):
    fake, sid, vault, cfg, eng = setup
    plan = _run(cfg, vault)
    assert len(plan.created) == 4 + 9 and not plan.warnings
    eng.run_pass()
    assert [l["name"] for l in fake.lists.values()] == ["Garden", "Workshop", "Kitchen", "Photos / videos"]
    assert _ordered(fake, "Workshop") == [
        "Build a workbench", "Buy lumber", "Cut the legs", "Tools",
        "Sort the toolbox by size. Donate what is left over.", "Sharpen chisels",
    ]
    t = {x["name"]: x for x in fake.tasks.values()}
    assert t["Cut the legs"]["parent"] == t["Build a workbench"]["id"]
    assert t["Tools"]["parent"] is None
    sort = t["Sort the toolbox by size. Donate what is left over."]
    assert "Things found in the garage" in sort["markdown_description"] and sort["parent"] == t["Tools"]["id"]
    assert all(x["priority"]["priority"] == "normal" for x in fake.tasks.values())
    assert all([a["id"] for a in x["assignees"]] == [1] for x in fake.tasks.values())
    assert all(x["status"]["status"] == "to do" for x in fake.tasks.values())
    assert _ordered(fake, "Photos / videos") == ["Copy the card to the archive drive"]
    # re-run: nothing changes anywhere
    plan = _run(cfg, vault)
    assert not plan.created and not plan.updated
    n = len(fake.calls)
    eng.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_outline_update_run(setup):
    fake, sid, vault, cfg, eng = setup
    _run(cfg, vault)
    eng.run_pass()
    # progress made in ClickUp is kept; the outline's own fields come back; new items are added
    t = {x["name"]: x for x in fake.tasks.values()}
    fake._apply(t["Plant tomatoes"], {"status": "complete", "priority": 1})
    eng.run_pass()
    plan = _run(cfg, vault, OUTLINE.replace("\t- Water the beds\n", "\t- Water the beds\n\t- Pull weeds\n"))
    assert [Path(c).name for c in plan.created] == ["Pull weeds.md"]
    assert any("Plant tomatoes" in u and "priority" in u for u in plan.updated)
    eng.run_pass()
    t = {x["name"]: x for x in fake.tasks.values()}
    assert t["Plant tomatoes"]["status"]["status"] == "complete"
    assert t["Plant tomatoes"]["priority"]["priority"] == "normal"
    assert _ordered(fake, "Garden") == ["Plant tomatoes", "Water the beds", "Pull weeds"]
