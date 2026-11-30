from clickup_sync.notes.note import DateStr, Note, render_scalar

SAMPLE = """---
type: task
project: "[[Garden]]"
status: todo   # a comment
priority:
created: 2026-11-29
tags:
    - linux
    - weird
aliases: ["a / b"]
---
Body line.

## Subtasks
- [ ] one
"""


def test_roundtrip_untouched():
    n = Note.parse(SAMPLE)
    assert n.render() == SAMPLE
    assert n.fm["status"] == "todo"
    assert n.fm["tags"] == ["linux", "weird"]


def test_set_only_changes_one_line():
    n = Note.parse(SAMPLE)
    assert n.set("status", "doing")
    assert n.render() == SAMPLE.replace("status: todo   # a comment", "status: doing")


def test_set_same_value_noop():
    n = Note.parse(SAMPLE)
    assert not n.set("priority", None)
    assert not n.set("tags", ["linux", "weird"])
    assert n.render() == SAMPLE


def test_replace_block_list_and_flow_list():
    n = Note.parse(SAMPLE)
    n.set("tags", ["x"])
    n.set("aliases", ["c", "d: e"])
    out = n.render()
    assert "tags:\n  - x\naliases: [c, \"d: e\"]\n---" in out


def test_append_and_delete():
    n = Note.parse(SAMPLE)
    n.set("clickup_id", "86b0x3k2a")
    n.set("clickup_updated", 1764518400123)
    n.delete("created")
    out = n.render()
    assert "created:" not in out
    assert out.endswith("clickup_id: 86b0x3k2a\nclickup_updated: 1764518400123\n---\nBody line.\n\n## Subtasks\n- [ ] one\n")


def test_crlf_preserved():
    text = SAMPLE.replace("\n", "\r\n")
    n = Note.parse(text)
    assert n.render() == text
    n.set("status", "done")
    assert "status: done\r\n" in n.render()


def test_no_frontmatter():
    n = Note.parse("just text\n")
    assert n.render() == "just text\n"
    n.set("clickup_id", "abc")
    assert n.render() == "---\nclickup_id: abc\n---\njust text\n"


def test_scalar_quoting():
    assert render_scalar("to do") == "to do"
    assert render_scalar("[[Garden]]") == '"[[Garden]]"'
    assert render_scalar("123") == '"123"'
    assert render_scalar("yes") == '"yes"'
    assert render_scalar("in progress (waiting)") == "in progress (waiting)"
    assert render_scalar("2026-12-15") == '"2026-12-15"'
    assert render_scalar(DateStr("2026-12-15")) == "2026-12-15"
    assert render_scalar("a: b") == '"a: b"'
    assert render_scalar("") == '""'


def test_new_note():
    n = Note.new("x.md", {"type": "task", "tags": []}, "hello\n")
    assert n.render() == "---\ntype: task\ntags: []\n---\nhello\n"
