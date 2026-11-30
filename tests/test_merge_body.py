from clickup_sync.merge import merge, merge_checklists, merge_sets
from clickup_sync.naming import rewrite_links, sanitize, parse_link
from clickup_sync.notes.body import parse_body, render_body, Checklist


def B(**kw):
    return {k: {"l": v, "r": v} for k, v in kw.items()}


def test_merge_table():
    base = B(status="to do", priority=None, due="2026-12-01", description="x")
    local = {"status": "in progress", "priority": None, "due": "2026-12-01", "description": "x"}
    remote = {"status": "to do", "priority": "high", "due": "2026-12-20", "description": "x"}
    r = merge(base, local, remote, newer="remote", fields=["status", "priority", "due", "description"])
    assert r.push == {"status": "in progress"}
    assert r.pull == {"priority": "high", "due": "2026-12-20"}
    assert not r.conflicts


def test_scalar_conflict_newest_wins():
    r = merge(B(due="a"), {"due": "b"}, {"due": "c"}, newer="local", fields=["due"])
    assert r.push == {"due": "b"} and r.conflicts[0].kept == "local"


def test_body_conflict_keeps_local():
    r = merge(B(description="a"), {"description": "b"}, {"description": "c"}, newer="remote", fields=["description"])
    assert r.body_conflict == "c" and not r.push and not r.pull


def test_lossy_roundtrip_is_not_a_change():
    base = {"description": {"l": "- a", "r": "*   a"}}
    r = merge(base, {"description": "- a"}, {"description": "*   a"}, newer="remote", fields=["description"])
    assert not r.push and not r.pull and not r.conflicts


def test_merge_sets():
    assert merge_sets(["a", "b"], ["a", "b", "c"], ["a"]) == ["a", "c"]


def test_pull_only_overrides_local():
    r = merge(B(status="a"), {"status": "b"}, {"status": "a"}, newer="local", fields=["status"], can_push=False)
    assert r.pull == {"status": "a"} and not r.push


def test_merge_checklists():
    base = [{"name": "Checklist", "items": [{"name": "a", "resolved": False, "children": []}, {"name": "b", "resolved": False, "children": []}]}]
    local = [{"name": "Checklist", "items": [{"name": "a", "resolved": True, "children": []}, {"name": "b", "resolved": False, "children": []}, {"name": "c", "resolved": False, "children": []}]}]
    remote = [{"name": "Checklist", "items": [{"name": "a", "resolved": False, "children": []}, {"name": "d", "resolved": False, "children": []}]}]
    m = merge_checklists(base, local, remote)
    names = [(i["name"], i["resolved"]) for i in m[0]["items"]]
    assert names == [("a", True), ("d", False), ("c", False)]


def test_body_split_and_render():
    text = "Intro text.\n\n## Checklist\n- [ ] one\n  - [x] child\n- [x] two\n\n> [!warning] Sync conflict: due\n> Kept x\n"
    b = parse_body(text, {"Checklist"})
    assert b.description == "Intro text."
    assert b.checklists[0].items[0].children[0].resolved
    assert len(b.conflicts) == 1
    out = render_body(b.description, b.checklists, b.conflicts)
    assert out == "Intro text.\n\n## Checklist\n- [ ] one\n  - [x] child\n- [x] two\n\n> [!warning] Sync conflict: due\n> Kept x\n"


def test_non_checklist_heading_stays_in_description():
    b = parse_body("## Notes\n- [ ] not a checklist\n", {"Checklist"})
    assert b.checklists == [] and "not a checklist" in b.description


def test_naming():
    assert sanitize("photos / videos") == "photos - videos"
    assert sanitize('a: b?') == "a b"
    assert parse_link("[[Foo|bar]]") == ("name", "Foo")
    assert parse_link("https://app.clickup.com/t/86b0x3k2a") == ("id", "86b0x3k2a")
    assert rewrite_links("see [[Old]], [[Old|x]], [[dir/Old#h]] and [[Older]]", "Old", "New") == "see [[New]], [[New|x]], [[dir/New#h]] and [[Older]]"
