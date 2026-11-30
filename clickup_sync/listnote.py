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
RENDER_VERSION = 3  # bump when the output format or selection changes, to regenerate every index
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
        "This file is rewritten whenever the list changes; edits here are lost. Edit the task notes instead. -->"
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
