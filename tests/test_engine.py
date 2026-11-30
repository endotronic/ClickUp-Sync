import os
import time
from pathlib import Path

import pytest

from clickup_sync.api.client import ClickUpClient
from clickup_sync.config import Config, SpaceConfig
from clickup_sync.engine import Engine
from clickup_sync.state.db import StateDB

from fake_clickup import TEAM, FakeClickUp


@pytest.fixture
def env(tmp_path):
    fake = FakeClickUp()
    sid = fake.add_space("Home")
    lid = fake.add_list(sid, "Chores", content="List about chores")
    vault = tmp_path / "vault"

    def make(**cfg_kw):
        cfg = Config(vault_path=vault, state_path=tmp_path / "state.sqlite", workspace_id=TEAM, timezone="UTC", **cfg_kw)
        client = ClickUpClient("tok", transport=fake.transport(), dry_run=cfg.dry_run)
        return Engine(cfg, client, StateDB(cfg.state_path))

    return fake, sid, lid, vault, make


def read(p: Path) -> str:
    return p.read_text()


def touch_later(p: Path, text: str) -> None:
    p.write_text(text)
    t = time.time() + 5
    os.utime(p, (t, t))


def test_import_and_idempotent(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Fix sink / drain", priority=2, markdown_content="Call the plumber.\n- ask about price", tags=["house"])
    b = fake.add_task(lid, "Buy parts", parent=a)
    fake.deps.append({"task_id": a, "depends_on": b})
    e = make()
    e.run_pass()
    note = vault / "Home/Chores/Fix sink - drain.md"
    assert note.exists()
    text = read(note)
    assert "aliases:\n  - Fix sink / drain" in text
    assert "priority: high" in text
    assert 'blocked_by:\n  - "[[Buy parts]]"' in text
    assert "*   ask about price" in text
    sub = read(vault / "Home/Chores/Buy parts.md")
    assert 'parent: "[[Fix sink - drain]]"' in sub and 'blocking:\n  - "[[Fix sink - drain]]"' in sub
    assert read(vault / "Home/Chores/Chores.md").endswith("---\nList about chores\n")
    ix = read(vault / "Home/Chores/_INDEX.md")
    assert ix.startswith("<!-- clickup-sync: generated")
    assert ix.endswith("-->\n\n[↑ Home](<../_INDEX.md>) · [Chores](<Chores.md>)\n\n## to do\n- [[Fix sink - drain|Fix sink / drain]]\n  - [[Buy parts]]\n")
    # second pass: no writes in either direction
    before = {p: p.read_bytes() for p in vault.rglob("*.md")}
    n = len(fake.calls)
    stats = e.run_pass()
    assert {p: p.read_bytes() for p in vault.rglob("*.md")} == before
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]
    assert not stats


def test_local_edits_push(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Mow lawn")
    b = fake.add_task(lid, "Get gas")
    e = make()
    e.run_pass()
    p = vault / "Home/Chores/Mow lawn.md"
    text = read(p)
    text = text.replace("status: to do", "status: in progress")
    text = text.replace("---\n", "---\n", 1).replace("clickup_id", 'due: 2026-12-15\ntags: [yard]\nblocked_by: ["[[Get gas]]"]\nclickup_id', 1)
    text += "Use the new mower.\n\n## Checklist\n- [ ] edge\n- [x] bag\n"
    touch_later(p, text)
    e.run_pass()
    t = fake.tasks[a]
    assert t["status"]["status"] == "in progress"
    assert [x["name"] for x in t["tags"]] == ["yard"]
    assert t["due_date"] and not t.get("due_date_time")
    assert {"task_id": a, "depends_on": b} in fake.deps
    assert t["markdown_description"] == "Use the new mower."
    items = [(i["name"], i["resolved"]) for i in t["checklists"][0]["items"]]
    assert items == [("edge", False), ("bag", True)]
    # the note is not rewritten by the push, and another pass is a no-op
    assert read(p) == text
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_remote_edits_pull_preserve_formatting(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Clean gutters")
    e = make()
    e.run_pass()
    p = vault / "Home/Chores/Clean gutters.md"
    custom = read(p).replace("type: task\n", "type: task\nmy_prop: keep me   # comment\n")
    p.write_text(custom)
    e.run_pass()
    fake._apply(fake.tasks[a], {"status": "complete", "priority": 1})
    e.run_pass()
    text = read(p)
    assert "my_prop: keep me   # comment" in text
    assert "status: complete" in text and "priority: urgent" in text and "completed:" in text


def test_both_sides_body_conflict(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Paint", markdown_content="Original")
    e = make()
    e.run_pass()
    p = vault / "Home/Chores/Paint.md"
    touch_later(p, read(p).replace("Original", "Local version"))
    fake._apply(fake.tasks[a], {"markdown_content": "Remote version", "priority": 3})
    e.run_pass()
    text = read(p)
    assert "Local version" in text and "> Remote version" in text and "sync_conflict: true" in text
    assert "priority: normal" in text
    assert fake.tasks[a]["markdown_description"] == "Remote version"
    # user resolves
    resolved = text.split("> [!warning]")[0].rstrip() + "\n"
    resolved = resolved.replace("sync_conflict: true\n", "").replace("Local version", "Merged version")
    touch_later(p, resolved)
    e.run_pass()
    assert fake.tasks[a]["markdown_description"] == "Merged version"


def test_create_local_task_and_list(env):
    fake, sid, lid, vault, make = env
    e = make()
    e.run_pass()
    (vault / "Home/Chores/New thing.md").write_text("---\nstatus: to do\npriority: low\n---\nDo it.\n\n## Checklist\n- [ ] step\n")
    (vault / "Home/Chores/Child.md").write_text('---\nparent: "[[New thing]]"\n---\n')
    (vault / "Home/Garden").mkdir()
    (vault / "Home/Garden/Plant tomatoes.md").write_text("---\ntags: [veg]\n---\n")
    e.run_pass()
    names = {t["name"]: t for t in fake.tasks.values()}
    assert names["New thing"]["priority"]["priority"] == "low"
    assert names["New thing"]["checklists"][0]["items"][0]["name"] == "step"
    assert names["Child"]["parent"] == names["New thing"]["id"]
    garden = [l for l in fake.lists.values() if l["name"] == "Garden"]
    assert garden and names["Plant tomatoes"]["list"]["id"] == garden[0]["id"]
    assert "clickup_id: " + names["New thing"]["id"] in read(vault / "Home/Chores/New thing.md")
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_rename_remote_rewrites_links(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Old name")
    e = make()
    e.run_pass()
    other = vault / "Home/Elsewhere.md"
    other.write_text("See [[Old name]] and [[Old name|it]].\n")
    fake._apply(fake.tasks[a], {"name": "New name"})
    e.run_pass()
    assert (vault / "Home/Chores/New name.md").exists()
    assert not (vault / "Home/Chores/Old name.md").exists()
    assert read(other) == "See [[New name]] and [[New name|it]].\n"


def test_remote_delete_deletes_note(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Doomed")
    e = make()
    e.run_pass()
    del fake.tasks[a]
    e.run_pass()
    assert not (vault / "Home/Chores/Doomed.md").exists()
    assert not (vault / ".clickup-sync").exists()


def test_local_delete_deletes_task(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Gone soon")
    e = make()
    e.run_pass()
    (vault / "Home/Chores/Gone soon.md").unlink()
    e.run_pass()
    assert a not in fake.tasks
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]
    assert not (vault / "Home/Chores/Gone soon.md").exists()


def test_archive_is_a_folder_both_ways(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Old idea")
    b = fake.add_task(lid, "Done thing", status="complete")
    e = make()
    e.run_pass()
    live, arch = vault / "Home/Chores/Old idea.md", vault / "Home/Chores/_archive/Old idea.md"
    assert "status: complete" in read(vault / "Home/Chores/Done thing.md")  # closed stays in place
    # archived in ClickUp -> moved to the list's archive folder; dropped from the list note
    fake._apply(fake.tasks[a], {"archived": True})
    e.run_pass()
    assert arch.exists() and not live.exists() and "archived" not in read(arch)
    assert "Old idea" not in read(vault / "Home/Chores/Chores.md")
    # unarchive locally by moving it back -> ClickUp
    arch.rename(live)
    e.run_pass()
    assert fake.tasks[a]["archived"] is False
    assert not (vault / "Home/Chores/_archive").exists()
    # archive locally by moving it in; archived tasks keep syncing edits
    arch.parent.mkdir()
    live.rename(arch)
    e.run_pass()
    assert fake.tasks[a]["archived"] is True
    fake._apply(fake.tasks[a], {"priority": 1})
    e.run_pass()
    assert "priority: urgent" in read(arch)
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_legacy_archived_property_migrates(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Legacy")
    fake._apply(fake.tasks[a], {"archived": True})
    e = make()
    e.run_pass()
    arch = vault / "Home/Chores/_archive/Legacy.md"
    # simulate a note written by the old layout
    old = vault / "Home/Chores/Legacy.md"
    arch.rename(old)
    old.write_text(read(old).replace("type: task\n", "type: task\narchived: true\n"))
    e.run_pass()
    assert arch.exists() and not old.exists() and "archived:" not in read(arch)
    assert fake.tasks[a]["archived"] is True


def test_list_archive_and_delete(env):
    fake, sid, lid, vault, make = env
    l2 = fake.add_list(sid, "Errands")
    fake.add_task(l2, "Post office")
    fake.add_task(lid, "Dishes")
    e = make()
    e.run_pass()
    # archive the list in ClickUp -> its folder moves to Home/_archive/; tasks still synced
    fake.lists[l2]["archived"] = True
    e.run_pass()
    assert (vault / "Home/_archive/Errands/Errands.md").exists() and not (vault / "Home/Errands").exists()
    assert (vault / "Home/_archive/Errands/Post office.md").exists()
    # unarchive locally by moving the folder back -> ClickUp
    (vault / "Home/_archive/Errands").rename(vault / "Home/Errands")
    e.run_pass()
    assert fake.lists[l2]["archived"] is False
    # delete the list in ClickUp -> its folder goes, unsynced files stay
    (vault / "Home/Errands/scratch.txt").write_text("mine\n")
    fake.handler(__import__("httpx").Request("DELETE", f"https://api.clickup.com/api/v2/list/{l2}"))
    e.run_pass()
    assert not (vault / "Home/Errands/Post office.md").exists()
    assert not (vault / "Home/Errands/Errands.md").exists()
    assert (vault / "Home/Errands/scratch.txt").exists()
    # delete a list folder locally -> list deleted in ClickUp
    import shutil
    shutil.rmtree(vault / "Home/Chores")
    e.run_pass()
    assert lid not in fake.lists and not [t for t in fake.tasks.values() if t["list"]["id"] == lid]
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]
    assert not (vault / "Home/Chores").exists()


def test_list_index_order_and_regeneration(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Alpha")
    b = fake.add_task(lid, "Bravo", status="in progress")
    c = fake.add_task(lid, "Charlie")
    fake.add_task(lid, "Closed one", status="complete")
    e = make()
    e.run_pass()
    ix = vault / "Home/Chores/_INDEX.md"
    body = read(ix).split("-->", 1)[1]
    assert body == "\n\n[↑ Home](<../_INDEX.md>) · [Chores](<Chores.md>)\n\n## to do\n- [[Alpha]]\n- [[Charlie]]\n\n## in progress\n- [[Bravo]]\n"
    # edits are overwritten on the next change; the index is never a task
    ix.write_text(read(ix) + "my edit\n")
    fake.tasks[c]["orderindex"] = "-1"  # reorder in ClickUp
    fake._apply(fake.tasks[c], {})
    e.run_pass()
    text = read(ix)
    assert "my edit" not in text and "## to do\n- [[Charlie]]\n- [[Alpha]]" in text
    assert not [t for t in fake.tasks.values() if t["name"] == "_INDEX"]
    # ungrouped view
    fake.grouping = "none"
    fake._apply(fake.tasks[a], {"name": "Alpha 2"})
    e.run_pass()
    assert "\n## " not in read(ix).split("-->", 1)[1]
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if "view" in c[1]]
    # deleted index comes back
    ix.unlink()
    e.run_pass()
    assert ix.exists()


def test_list_description_two_way_and_migration(env):
    fake, sid, lid, vault, make = env
    e = make()
    e.run_pass()
    ln = vault / "Home/Chores/Chores.md"
    ln.write_text(read(ln).replace("List about chores", "Local description"))
    e.run_pass()
    assert fake.lists[lid]["content"] == "Local description"
    fake.lists[lid]["content"] = "Remote description"
    e.run_pass()
    assert read(ln).endswith("---\nRemote description\n")
    # a list note written by the old layout (generated body) gets the description back
    ln.write_text(read(ln).split("---\n", 2)[0] + "---\n" + read(ln).split("---\n", 2)[1] + "---\n<!-- clickup-sync: generated ... -->\n\n## to do\n- [[X]]\n")
    e.run_pass()
    assert read(ln).endswith("---\nRemote description\n")
    assert fake.lists[lid]["content"] == "Remote description"


def test_pull_only_recreates_deleted_note(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Keep me")
    e = make(spaces=[SpaceConfig(name="Home", mode="pull_only")])
    e.run_pass()
    (vault / "Home/Chores/Keep me.md").unlink()
    e.run_pass()
    assert a in fake.tasks and (vault / "Home/Chores/Keep me.md").exists()


def test_deletion_hold(env):
    fake, sid, lid, vault, make = env
    ids = [fake.add_task(lid, f"T{i}") for i in range(8)]
    e = make()
    e.run_pass()
    for i in ids:
        del fake.tasks[i]
    e.run_pass()
    assert e.deletion_hold
    assert len(list((vault / "Home/Chores").glob("T*.md"))) == 8


def test_dry_run_changes_nothing(env):
    fake, sid, lid, vault, make = env
    fake.add_task(lid, "Something")
    e = make(dry_run=True)
    e.run_pass()
    assert not vault.exists() or not list(vault.rglob("*.md"))
    assert not [c for c in fake.calls if c[0] != "GET"]


def test_pull_only_space_does_not_push(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Read only")
    e = make(spaces=[SpaceConfig(name="Home", mode="pull_only")])
    e.run_pass()
    p = vault / "Home/Chores/Read only.md"
    touch_later(p, read(p).replace("status: to do", "status: complete"))
    (vault / "Home/Chores/Local only.md").write_text("hi\n")
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]
    assert "status: to do" in read(p)


def test_folders_and_moves(env):
    fake, sid, lid, vault, make = env
    fid = fake.add_folder(sid, "Projects")
    plid = fake.add_list(sid, "Alpha", folder_id=fid)
    a = fake.add_task(plid, "Design")
    b = fake.add_task(lid, "Sweep")
    e = make()
    e.run_pass()
    assert (vault / "Home/Projects/Projects.md").exists()
    assert (vault / "Home/Projects/Alpha/Design.md").exists()
    # local move -> remote move
    (vault / "Home/Chores/Sweep.md").rename(vault / "Home/Projects/Alpha/Sweep.md")
    e.run_pass()
    assert fake.tasks[b]["list"]["id"] == plid
    # remote move -> file move
    fake.tasks[a]["list"] = {"id": lid}
    fake.tasks[a]["date_updated"] = str(fake.tick())
    e.run_pass()
    assert (vault / "Home/Chores/Design.md").exists() and not (vault / "Home/Projects/Alpha/Design.md").exists()
    # new local folder with a list inside
    (vault / "Home/Ideas/Someday").mkdir(parents=True)
    (vault / "Home/Ideas/Someday/Learn piano.md").write_text("x\n")
    e.run_pass()
    assert "Ideas" in [f["name"] for f in fake.folders.values()]
    some = [l for l in fake.lists.values() if l["name"] == "Someday"][0]
    assert some["folder"]["id"] in fake.folders
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_dry_run_then_pull_never_deletes(env):
    """Regression: a dry run recorded paths it never created; the next pull then 'saw' a deleted
    space and deleted it in ClickUp."""
    fake, sid, lid, vault, make = env
    fake.add_task(lid, "Precious")
    make(dry_run=True).run_pass()
    e = make()
    e.run_pass(pull=True, push=False)
    assert sid in fake.spaces and lid in fake.lists
    assert not [c for c in fake.calls if c[0] in ("DELETE", "PUT", "POST")]
    assert (vault / "Home/Chores/Precious.md").exists()


def test_pull_only_run_never_deletes_remote(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Stay")
    e = make()
    e.run_pass()
    import shutil
    shutil.rmtree(vault / "Home/Chores")
    e.run_pass(pull=True, push=False)
    assert lid in fake.lists and a in fake.tasks


def test_space_deletion_needs_confirmation(env):
    fake, sid, lid, vault, make = env
    fake.add_task(lid, "One task")
    e = make()
    e.run_pass()
    import shutil
    shutil.rmtree(vault / "Home")
    e.run_pass()
    assert sid in fake.spaces and e.deletion_hold
    e.confirm_deletions = True
    e.run_pass()
    assert sid not in fake.spaces


def test_assignees_are_person_notes(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Wash car", assignees=[1])
    e = make()
    e.run_pass()
    text = read(vault / "Home/Chores/Wash car.md")
    assert 'assignees:\n  - "[[Test User]]"' in text
    person = read(vault / "Assignees/Test User.md")
    assert "type: person" in person and 'clickup_user_id: "1"' in person
    # a person note at the top level, renamed by the user, still resolves via clickup_user_id
    (vault / "Assignees/Test User.md").rename(vault / "Me.md")
    (vault / "Home/Chores/Wash car.md").write_text(text.replace("[[Test User]]", "[[Me]]"))
    b = fake.add_task(lid, "Fold laundry", assignees=[1])
    e.run_pass()
    assert '"[[Me]]"' in read(vault / "Home/Chores/Fold laundry.md")
    assert not (vault / "Assignees/Test User.md").exists()
    # assigning locally by link pushes
    p = vault / "Home/Chores/Wash car.md"
    touch_later(p, read(p).replace('assignees:\n  - "[[Me]]"\n', ""))
    e.run_pass()
    assert fake.tasks[a]["assignees"] == []
    touch_later(p, read(p).replace("type: task\n", 'type: task\nassignees: ["[[Me]]"]\n'))
    e.run_pass()
    assert [x["id"] for x in fake.tasks[a]["assignees"]] == [1]
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]


def test_plain_assignee_names_migrate_to_links(env):
    fake, sid, lid, vault, make = env
    fake.add_task(lid, "Old style", assignees=[1])
    e = make()
    e.run_pass()
    p = vault / "Home/Chores/Old style.md"
    p.write_text(read(p).replace('"[[Test User]]"', "Test User"))
    e.db.kv_set("layout_version", 1)  # as if written by an older layout
    e.run_pass()
    assert '"[[Test User]]"' in read(p)


def test_docs_including_archived_and_task_docs(env):
    fake, sid, lid, vault, make = env
    t = fake.add_task(lid, "Has a doc")
    d1 = fake.add_doc("Plan", {"id": sid, "type": 4})
    fake.add_page(d1, "Overview", "Hello")
    d2 = fake.add_doc("Dashboard", {"id": sid, "type": 4}, archived=True)
    fake.add_page(d2, "Dashboard", "Old stats")
    d3 = fake.add_doc("Task notes", {"id": t, "type": 1})
    fake.add_page(d3, "Notes", "About the task")
    d4 = fake.add_doc("Workspace doc", {"id": TEAM, "type": 7})
    fake.add_page(d4, "Top", "ws")
    e = make()
    e.run_pass()
    assert read(vault / "Home/Docs/Plan/Overview.md").endswith("Hello\n")
    assert read(vault / "Home/Docs/_archive/Dashboard/Dashboard.md").endswith("Old stats\n")
    assert read(vault / "Home/Chores/Docs/Task notes/Notes.md").endswith("About the task\n")
    assert read(vault / "Docs/Workspace doc/Top.md").endswith("ws\n")  # spaces: all -> workspace docs on
    # unchanged docs are not re-read
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if "/pages" in c[1]]
    # archived in ClickUp later -> the doc folder moves to the archive folder
    fake.docs[d1]["archived"] = True
    e.run_pass()
    assert (vault / "Home/Docs/_archive/Plan/Overview.md").exists() and not (vault / "Home/Docs/Plan").exists()
    # local edit to a page pushes
    p = vault / "Home/Docs/_archive/Plan/Overview.md"
    p.write_text(read(p).replace("Hello", "Hello again"))
    e.run_pass()
    assert [x for x in fake.pages.values() if x["name"] == "Overview"][0]["content"] == "Hello again"


def test_names_differing_only_in_case_do_not_collide(env):
    fake, sid, lid, vault, make = env
    fake.add_list(sid, "chores")  # vs "Chores"
    d1 = fake.add_doc("Health dashboard", {"id": sid, "type": 4})
    fake.add_page(d1, "P", "1")
    d2 = fake.add_doc("Health Dashboard", {"id": sid, "type": 4})
    fake.add_page(d2, "P", "2")
    make().run_pass()
    names = sorted(p.name.casefold() for p in (vault / "Home").iterdir())
    assert len(names) == len(set(names)), names
    docs = sorted(p.name.casefold() for p in (vault / "Home/Docs").iterdir())
    assert len(docs) == len(set(docs)) == 2, docs


def test_index_nests_subtasks_of_tasks_from_other_lists(env):
    fake, sid, lid, vault, make = env
    other = fake.add_list(sid, "Projects")
    p = fake.add_task(other, "Big project")
    fake.add_task(other, "Step one", parent=p)
    # the view of Chores also shows Big project (ClickUp "tasks in multiple lists")
    real = fake.handler

    def handler(req):
        r = real(req)
        if req.url.path.endswith(f"/view/v-{lid}/task"):
            import httpx, json
            d = json.loads(r.content)
            d["tasks"].insert(0, fake._task_out(fake.tasks[p]))
            return httpx.Response(200, json=d)
        return r

    fake.handler = handler
    make().run_pass()
    ix = read(vault / "Home/Chores/_INDEX.md")
    assert "- [[Big project]]\n  - [[Step one]]" in ix


def test_hierarchy_indexes(env):
    fake, sid, lid, vault, make = env
    fid = fake.add_folder(sid, "Projects")
    pl = fake.add_list(sid, "Alpha", folder_id=fid)
    fake.add_task(pl, "Design")
    fake.add_task(lid, "Dishes")
    fake.add_task(lid, "Done", status="complete")
    old = fake.add_list(sid, "Old stuff")
    fake.lists[old]["archived"] = True
    d = fake.add_doc("Plan", {"id": sid, "type": 4})
    fake.add_page(d, "Plan", "x")
    fake.add_space("Work")
    e = make()
    e.run_pass()
    root = read(vault / "_INDEX.md")
    assert "- [Home](<Home/_INDEX.md>)\n- [Work](<Work/_INDEX.md>)" in root
    home = read(vault / "Home/_INDEX.md")
    assert "[↑ All spaces](<../_INDEX.md>) · [Home](<Home.md>)" in home
    assert "- [Projects](<Projects/_INDEX.md>)\n  - [Alpha (1 open)](<Projects/Alpha/_INDEX.md>)\n- [Chores (1 open)](<Chores/_INDEX.md>)" in home
    assert "## Docs\n- [Plan](<Docs/Plan/Plan.md>)" in home
    assert "## Archived\n- [Old stuff (0 open)](<_archive/Old stuff/_INDEX.md>)" in home
    folder = read(vault / "Home/Projects/_INDEX.md")
    assert "[↑ Home](<../_INDEX.md>)" in folder and "- [Alpha (1 open)](<Alpha/_INDEX.md>)" in folder
    assert "[↑ Projects](<../_INDEX.md>)" in read(vault / "Home/Projects/Alpha/_INDEX.md")
    assert "[↑ Home](<../../_INDEX.md>)" in read(vault / "Home/_archive/Old stuff/_INDEX.md")
    # every link in every index resolves to a file
    import re
    for ix in vault.rglob("_INDEX.md"):
        for target in re.findall(r"\]\(<([^>]+)>\)", read(ix)):
            assert (ix.parent / target).resolve().exists(), (ix, target)
    stats = e.run_pass()
    assert not stats, stats


def test_default_mode_pull_only_for_all_spaces(env):
    fake, sid, lid, vault, make = env
    a = fake.add_task(lid, "Read me")
    e = make(default_mode="pull_only")
    e.run_pass()
    p = vault / "Home/Chores/Read me.md"
    touch_later(p, read(p).replace("status: to do", "status: complete"))
    (vault / "Home/Chores/New local.md").write_text("x\n")
    n = len(fake.calls)
    e.run_pass()
    assert not [c for c in fake.calls[n:] if c[0] != "GET"]
