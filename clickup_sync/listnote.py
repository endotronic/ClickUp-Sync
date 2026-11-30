"""Generated list indexes: <List>/_INDEX.md lists the list's tasks as links, in the order and
grouping of the list's default ClickUp view.

The file is derived entirely from ClickUp and the task notes; it is rewritten whenever the list
changes, so edits to it are lost (it says so at the top). The list's own folder note keeps the
list description, which syncs both ways.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .api.client import ClickUpError

if TYPE_CHECKING:
    from .engine import Container, Engine, RemoteTree

log = logging.getLogger("clickup_sync")

MARKER = "<!-- clickup-sync:"
RENDER_VERSION = 4  # bump when the output format or selection changes, to regenerate every index
CLOSED_TYPES = ("closed", "done")


def _signature(engine: "Engine", c: "Container", tasks: list[dict]) -> str:
    items = sorted(
        (t["id"], str(t.get("date_updated")), engine.id_to_rel.get(t["id"], ""), bool(t.get("archived")))
        for t in tasks
    )
    payload = [RENDER_VERSION, c.name, items]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:24]


def _pick_view(views: dict) -> dict | None:
    req = (views.get("required_views") or {}).get("list")
    if req:
        return req
    for v in views.get("views") or []:
        if v.get("type") == "list":
            return v
    return None


def _group_key(field: str, t: dict) -> str | None:
    if field == "status":
        return (t.get("status") or {}).get("status") or "no status"
    if field == "priority":
        return ((t.get("priority") or {}).get("priority") or "no priority")
    if field == "assignee":
        names = sorted(a.get("username") or a.get("email") or str(a.get("id")) for a in t.get("assignees") or [])
        return ", ".join(names) or "unassigned"
    if field == "tag":
        return ", ".join(sorted(x["name"] for x in t.get("tags") or [])) or "no tags"
    return None


def _fallback_order(engine: "Engine", c: "Container", tasks: list[dict], tree: "RemoteTree") -> list[dict]:
    """Without a view: open, unarchived top-level tasks grouped by status order, then ClickUp order."""
    statuses = c.obj.get("statuses") or (tree.spaces.get(c.space_id) or {}).get("statuses") or []
    rank = {s["status"]: i for i, s in enumerate(statuses)}
    top = [
        t for t in tasks
        if not t.get("parent") and not t.get("archived") and (t.get("status") or {}).get("type") not in CLOSED_TYPES
    ]
    return sorted(top, key=lambda t: (rank.get((t.get("status") or {}).get("status"), 999), float(t.get("orderindex") or 0)))


def render(
    engine: "Engine", c: "Container", ordered: list[dict], all_tasks: list[dict], view: dict | None
) -> str:
    grouping = (view or {}).get("grouping") or {"field": "status"}
    field = None if grouping.get("ignore") or grouping.get("field") in (None, "none") else grouping.get("field")
    settings = (view or {}).get("settings") or {}
    show_closed_sub = bool(settings.get("show_closed_subtasks"))
    shown = {t["id"] for t in ordered}
    children: dict[str, list[dict]] = {}
    for t in all_tasks:
        p = t.get("parent")
        if not p or t["id"] in shown or t.get("archived"):
            continue
        if not show_closed_sub and (t.get("status") or {}).get("type") in CLOSED_TYPES:
            continue
        children.setdefault(p, []).append(t)
    for kids in children.values():
        kids.sort(key=lambda t: float(t.get("orderindex") or 0))

    def link(t: dict) -> str:
        rel = engine.id_to_rel.get(t["id"])
        name = t["name"].strip()
        if not rel:
            return name
        stem = Path(rel).stem
        return f"[[{stem}]]" if stem == name else f"[[{stem}|{name.replace('|', '-')}]]"

    def lines_for(t: dict, depth: int, seen: set[str]) -> list[str]:
        if t["id"] in seen:
            return []
        seen.add(t["id"])
        out = [f"{'  ' * depth}- {link(t)}"]
        for ch in children.get(t["id"], []):
            out += lines_for(ch, depth + 1, seen)
        return out

    view_desc = "default ordering"
    if view:
        view_desc = f'view "{view.get("name") or "List"}"' + (f", grouped by {field}" if field else "")
    parts = [
        f'{MARKER} generated from the ClickUp list "{c.name}" ({view_desc}). '
        "This file is rewritten whenever the list changes; edits here are lost. Edit the task notes instead. -->",
        nav_line(engine, c),
    ]
    seen: set[str] = set()
    if not ordered:
        parts.append("_No tasks._")
    elif field:
        group: str | None = None
        block: list[str] = []
        for t in ordered:
            key = _group_key(field, t)
            if key != group:
                if block:
                    parts.append("\n".join(block))
                group, block = key, [f"## {key}"]
            block += lines_for(t, 0, seen)
        if block:
            parts.append("\n".join(block))
    else:
        parts.append("\n".join(sum((lines_for(t, 0, seen) for t in ordered), [])))
    return "\n\n".join(parts) + "\n"


def sync_list_notes(engine: "Engine", tree: "RemoteTree") -> None:
    if not engine.cfg.layout.generate_list_notes:
        return
    by_list: dict[str, list[dict]] = {}
    for t in tree.tasks.values():
        by_list.setdefault((t.get("list") or {}).get("id"), []).append(t)
    refresh = engine.cfg.layout.list_view_refresh_minutes * 60
    for c in [c for c in engine.containers.values() if c.kind == "list"]:
        rel = f"{c.rel}/{engine.cfg.layout.list_index_file}"
        path = engine.root / rel
        try:
            current = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            current = None
        tasks = by_list.get(c.cid, [])
        sig = _signature(engine, c, tasks)
        row = engine.db.get("list", c.cid)
        extra = dict(row.extra) if row else {}
        state = extra.get("view") or {}
        fresh = time.time() - state.get("at", 0) < refresh
        if state.get("sig") == sig and fresh and current is not None and current.startswith(MARKER):
            continue
        view = None
        ordered: list[dict] | None = None
        try:
            view = _pick_view(engine.client.get(f"list/{c.cid}/view"))
            if view:
                ordered = []
                page = 0
                while True:
                    d = engine.client.get(f"view/{view['id']}/task", params={"page": page})
                    ordered += d.get("tasks") or []
                    if d.get("last_page", True) or not d.get("tasks"):
                        break
                    page += 1
        except ClickUpError as e:
            log.warning('list "%s": cannot read its view (%s); using ClickUp order without view settings', c.name, e.status)
            view, ordered = None, None
        if ordered is None:
            ordered = _fallback_order(engine, c, tasks, tree)
        else:
            # The view can lag behind (e.g. a task deleted moments ago); keep only tasks we know
            # exist, and prefer our copy's name.
            # Tasks can also appear in lists other than their home list, so any synced task counts.
            mine = tree.tasks
            ordered = [dict(t, name=mine[t["id"]]["name"]) for t in ordered if t["id"] in mine]
        # subtasks come from every synced list: a task shown here may live in another list
        text = render(engine, c, ordered, list(tree.tasks.values()), view)
        if text != current:
            engine.writer.write_bytes(rel, text.encode("utf-8"))
            engine.index.add(rel)
            engine.index.forget(rel)
            engine.stats["list indexes written"] += 1
        extra["view"] = {"sig": sig, "at": time.time(), "id": (view or {}).get("id")}
        engine.db.update("list", c.cid, extra=extra)


def is_generated(body: str) -> bool:
    return body.startswith(MARKER)


# ------------------------------------------------------------------ hierarchy indexes
def md_link(label: str, from_dir: str, to_rel: str) -> str:
    """Relative Markdown link (works in Obsidian, git web views and plain editors)."""
    import os

    path = os.path.relpath(to_rel, from_dir or ".").replace(os.sep, "/")
    label = label.replace("[", "\\[").replace("]", "\\]")
    return f"[{label}](<{path}>)"


def _index_rel(engine: "Engine", dir_rel: str) -> str:
    f = engine.cfg.layout.list_index_file
    return f"{dir_rel}/{f}" if dir_rel else f


def _parent_container(engine: "Engine", c: "Container") -> "Container | None":
    tree = engine._tree
    if c.kind == "space" or tree is None:
        return None
    if c.kind == "folder":
        return engine.containers.get(c.space_id)
    l = tree.lists.get(c.cid) or {}
    return engine.containers.get(l.get("_folder_id") or l.get("_space_id"))


def nav_line(engine: "Engine", c: "Container") -> str:
    """'↑ Parent · Folder note' line at the top of an index."""
    parent = _parent_container(engine, c)
    up = md_link(f"↑ {parent.name}" if parent else "↑ All spaces", c.rel, _index_rel(engine, parent.rel if parent else ""))
    bits = [up]
    if engine.cfg.layout.folder_notes:
        bits.append(md_link(c.name, c.rel, engine._folder_note_rel(c.rel)))
    return " · ".join(bits)


def _open_count(tree: "RemoteTree", list_id: str) -> int:
    return sum(
        1
        for t in tree.tasks.values()
        if (t.get("list") or {}).get("id") == list_id
        and not t.get("archived")
        and (t.get("status") or {}).get("type") not in CLOSED_TYPES
    )


def _order(obj: dict) -> tuple:
    try:
        return (0, float(obj.get("orderindex")))
    except (TypeError, ValueError):
        return (1, 0.0)


def _doc_entries(engine: "Engine", base_dir: str, from_dir: str) -> tuple[list[str], list[str]]:
    """Links to the docs under <base_dir>/Docs (live, archived): each doc's main page."""
    out: tuple[list[str], list[str]] = ([], [])
    docs = engine.root / (f"{base_dir}/{engine.cfg.layout.docs_dir}" if base_dir else engine.cfg.layout.docs_dir)
    for archived, d in ((False, docs), (True, docs / engine.cfg.layout.archive_dir)):
        if not d.is_dir():
            continue
        for doc in sorted((p for p in d.iterdir() if p.is_dir() and p.name != engine.cfg.layout.archive_dir), key=lambda p: p.name.casefold()):
            pages = sorted(doc.glob("*.md"), key=lambda p: (p.stem != doc.name, p.name.casefold()))
            if not pages:
                continue
            rel = pages[0].relative_to(engine.root).as_posix()
            out[1 if archived else 0].append(f"- {md_link(doc.name, from_dir, rel)}")
    return out


def _container_line(engine: "Engine", c: "Container", from_dir: str, tree: "RemoteTree", depth: int = 0) -> list[str]:
    pad = "  " * depth
    label = c.name
    if c.kind == "list":
        label += f" ({_open_count(tree, c.cid)} open)"
    lines = [f"{pad}- {md_link(label, from_dir, _index_rel(engine, c.rel))}"]
    if c.kind == "folder":
        # an archived folder shows all its lists; a live one only its live lists (its archived
        # lists are in its own index)
        kids = _children(engine, c, tree, archived=False)
        if c.archived:
            kids += _children(engine, c, tree, archived=True)
        for l in kids:
            lines += _container_line(engine, l, from_dir, tree, depth + 1)
    return lines


def _children(engine: "Engine", c: "Container | None", tree: "RemoteTree", archived: bool) -> list["Container"]:
    """Direct children in ClickUp's order: folders first, then lists (spaces at the root)."""
    if c is None:
        kids = [engine.containers[s] for s in tree.spaces if s in engine.containers]
        return [k for k in kids if k.archived == archived]
    if c.kind == "space":
        folders = [engine.containers[f] for f, o in sorted(tree.folders.items(), key=lambda kv: _order(kv[1])) if o["space"]["id"] == c.cid and f in engine.containers]
        lists = [engine.containers[l] for l, o in sorted(tree.lists.items(), key=lambda kv: _order(kv[1])) if o["_space_id"] == c.cid and not o["_folder_id"] and l in engine.containers]
        kids = folders + lists
    elif c.kind == "folder":
        kids = [engine.containers[l] for l, o in sorted(tree.lists.items(), key=lambda kv: _order(kv[1])) if o["_folder_id"] == c.cid and l in engine.containers]
    else:
        kids = []
    return [k for k in kids if k.archived == archived]


def render_container_index(engine: "Engine", c: "Container | None", tree: "RemoteTree") -> str:
    here = c.rel if c else ""
    what = f'the ClickUp {c.kind} "{c.name}"' if c else "the ClickUp workspace"
    parts = [
        f"{MARKER} generated index of {what}. This file is rewritten whenever the structure changes; "
        "edits here are lost. -->"
    ]
    if c is not None:
        parts.append(nav_line(engine, c))
    live = sum((_container_line(engine, k, here, tree) for k in _children(engine, c, tree, archived=False)), [])
    archived = sum((_container_line(engine, k, here, tree) for k in _children(engine, c, tree, archived=True)), [])
    docs, arch_docs = _doc_entries(engine, here, here)
    parts.append("\n".join(live) if live else "_Nothing here yet._")
    if docs:
        parts.append("## Docs\n" + "\n".join(docs))
    if archived:
        parts.append("## Archived\n" + "\n".join(archived))
    if arch_docs:
        parts.append("## Archived docs\n" + "\n".join(arch_docs))
    return "\n\n".join(parts) + "\n"


def sync_hierarchy_indexes(engine: "Engine", tree: "RemoteTree") -> None:
    """_INDEX.md for the root, every space and every folder (lists have their own, above)."""
    if not engine.cfg.layout.generate_list_notes:
        return
    targets: list["Container | None"] = [None] + [c for c in engine.containers.values() if c.kind in ("space", "folder")]
    for c in targets:
        rel = _index_rel(engine, c.rel if c else "")
        text = render_container_index(engine, c, tree)
        try:
            current = (engine.root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            current = None
        if text != current:
            engine.writer.write_bytes(rel, text.encode("utf-8"))
            engine.index.add(rel)
            engine.stats["indexes written"] += 1
