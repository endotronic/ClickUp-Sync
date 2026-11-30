"""Convert ClickUp tasks and task notes to one canonical, comparable form, and back."""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .config import Config
from .naming import parse_link, sanitize, wikilink
from .notes.body import Checklist, ChecklistItem, normalize_md, parse_body
from .notes.note import DateStr, Note

log = logging.getLogger(__name__)

PRIORITY_NAMES = {1: "urgent", 2: "high", 3: "normal", 4: "low"}
PRIORITY_IDS = {v: k for k, v in PRIORITY_NAMES.items()}

# Fields that merge three-way. Order matters only for logs.
SCALAR_FIELDS = ["name", "status", "priority", "start", "due", "archived"]
SET_FIELDS = ["assignees", "tags", "blocked_by", "blocking", "links"]
OTHER_FIELDS = ["parent", "description", "checklists"]
MERGE_FIELDS = SCALAR_FIELDS + SET_FIELDS + OTHER_FIELDS
PULL_ONLY = ["completed"]

# frontmatter property names
P = {
    "status": "status",
    "priority": "priority",
    "assignees": "assignees",
    "tags": "tags",
    "start": "start",
    "due": "due",
    "completed": "completed",
    "created": "created",
    "parent": "parent",
    "blocked_by": "blocked_by",
    "blocking": "blocking",
    "links": "links",
    "attachments": "attachments",
    "aliases": "aliases",
    "archived": "archived",
}


@dataclass
class Ctx:
    cfg: Config
    tz: dt.tzinfo
    members_by_id: dict[str, str] = field(default_factory=dict)  # id -> display name
    members_by_name: dict[str, str] = field(default_factory=dict)  # casefolded name/email -> id
    # name resolution for wikilinks: stem -> clickup task id (None if note not linked)
    id_for_stem: Callable[[str], str | None] = lambda s: None
    stem_for_id: Callable[[str], str | None] = lambda i: None
    # assignees: canonical username -> value written in the note, and note value -> member id
    person_link: Callable[[str], str] = lambda name: name
    person_id: Callable[[str], str | None] | None = None

    def status_to_local(self, remote: str, space_map: dict[str, str] | None = None) -> str:
        m = space_map if space_map is not None else self.cfg.status_map
        for local, rem in m.items():
            if rem.casefold() == remote.casefold():
                return local
        return remote

    def status_to_remote(self, local: str, space_map: dict[str, str] | None = None) -> str:
        m = space_map if space_map is not None else self.cfg.status_map
        for loc, rem in m.items():
            if loc.casefold() == str(local).casefold():
                return rem.casefold()
        return str(local).casefold()

    def priority_to_local(self, name: str | None) -> str | None:
        if not name:
            return None
        pid = PRIORITY_IDS.get(name)
        for local, num in self.cfg.priority_map.items():
            if num == pid:
                return local
        return name

    def priority_to_canon(self, local: Any) -> str | None:
        if local is None or str(local).strip() == "":
            return None
        s = str(local).strip().casefold()
        for loc, num in self.cfg.priority_map.items():
            if loc.casefold() == s:
                return PRIORITY_NAMES.get(num)
        if s in PRIORITY_IDS:
            return s
        if s.isdigit() and int(s) in PRIORITY_NAMES:
            return PRIORITY_NAMES[int(s)]
        log.warning("unknown priority %r; ignoring", local)
        return None


# ------------------------------------------------------------------ dates
def ms_to_date(ms: Any, has_time: bool | None, tz: dt.tzinfo) -> str | None:
    """has_time=None: infer it. ClickUp stores all-day dates at 04:00 local time and the API
    does not reliably return the *_date_time flags."""
    if ms in (None, "", 0, "0"):
        return None
    d = dt.datetime.fromtimestamp(int(ms) / 1000, tz)
    if has_time is None:
        has_time = (d.hour, d.minute) != (4, 0)
    return d.strftime("%Y-%m-%dT%H:%M") if has_time else d.strftime("%Y-%m-%d")


def date_to_ms(s: str | None, tz: dt.tzinfo) -> tuple[int | None, bool]:
    if not s:
        return None, False
    s = str(s).strip()
    if "T" in s or " " in s:
        d = dt.datetime.fromisoformat(s.replace(" ", "T"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=tz)
        return int(d.timestamp() * 1000), True
    d = dt.date.fromisoformat(s[:10])
    # ClickUp's own UI stores all-day dates at 04:00 local time.
    return int(dt.datetime(d.year, d.month, d.day, 4, 0, tzinfo=tz).timestamp() * 1000), False


def norm_date(v: Any) -> str | None:
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%dT%H:%M")
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v).strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?", s)
    if not m:
        log.warning("unparseable date %r; ignoring", v)
        return None
    return f"{m.group(1)}T{m.group(2)}" if m.group(2) else m.group(1)


def local_tz(cfg: Config, user_tz: str | None = None) -> dt.tzinfo:
    import os

    for name in (cfg.timezone, os.environ.get("TZ"), user_tz):
        if name:
            try:
                return ZoneInfo(name)
            except Exception:
                pass
    return dt.datetime.now().astimezone().tzinfo  # type: ignore[return-value]


# --------------------------------------------------------------- checklists
def remote_checklists(task: dict) -> tuple[list[dict], dict]:
    """Return canonical checklists and an id map {"cl": {name: id}, "items": {"cl\x1fpath": id}}.

    ClickUp returns items either flat (with `parent` ids) or nested (full objects in `children`);
    both shapes are handled.
    """
    out = []
    ids: dict[str, Any] = {"cl": {}, "items": {}}
    for cl in sorted(task.get("checklists") or [], key=lambda c: (c.get("orderindex") or 0, str(c.get("date_created") or ""))):
        ids["cl"][cl["name"]] = cl["id"]
        every: dict[str, dict] = {}

        def collect(it: dict) -> None:
            every.setdefault(it["id"], it)
            for ch in it.get("children") or []:
                if isinstance(ch, dict) and "id" in ch:
                    if not ch.get("parent"):
                        ch = dict(ch, parent=it["id"])
                    collect(ch)

        for it in cl.get("items") or []:
            collect(it)
        kids: dict[str | None, list[dict]] = {}
        for it in every.values():
            par = it.get("parent")
            kids.setdefault(par if par in every else None, []).append(it)

        def build(parent: str | None, path: tuple[str, ...]) -> list[dict]:
            res = []
            for it in sorted(kids.get(parent, []), key=lambda i: (i.get("orderindex") or 0, str(i.get("date_created") or ""))):
                p = path + (it["name"].strip(),)
                ids["items"][cl["name"] + "\x1f" + "\x1f".join(p)] = it["id"]
                res.append({"name": it["name"].strip(), "resolved": bool(it.get("resolved")), "children": build(it["id"], p)})
            return res

        out.append({"name": cl["name"], "items": build(None, ())})
    return out, ids


# ---------------------------------------------------------------- remote
def remote_canon(task: dict, ctx: Ctx) -> dict:
    me = task["id"]
    deps = task.get("dependencies") or []
    blocked_by = sorted({d["depends_on"] for d in deps if d.get("task_id") == me and d.get("depends_on") != me})
    blocking = sorted({d["task_id"] for d in deps if d.get("depends_on") == me and d.get("task_id") != me})
    links = set()
    for l in task.get("linked_tasks") or []:
        other = l.get("link_id") if l.get("task_id") == me else l.get("task_id")
        if other and other != me:
            links.add(other)
    desc = task.get("markdown_description")
    if desc is None:
        desc = task.get("description") or ""
    checklists, _ = remote_checklists(task)
    pr = task.get("priority")
    return {
        "name": task["name"].strip(),
        "status": (task.get("status") or {}).get("status", "").casefold(),
        "priority": (pr or {}).get("priority") if pr else None,
        "assignees": sorted(ctx.members_by_id.get(str(a["id"]), a.get("username") or a.get("email") or str(a["id"])) for a in task.get("assignees") or []),
        "tags": sorted({t["name"].casefold() for t in task.get("tags") or []}),
        "start": ms_to_date(task.get("start_date"), task.get("start_date_time"), ctx.tz),
        "due": ms_to_date(task.get("due_date"), task.get("due_date_time"), ctx.tz),
        "completed": ms_to_date(task.get("date_closed"), False, ctx.tz),
        "parent": task.get("parent") or None,
        "blocked_by": blocked_by,
        "blocking": blocking,
        "links": sorted(links),
        "description": normalize_md(desc),
        "checklists": checklists,
        "archived": bool(task.get("archived")),
    }


# ----------------------------------------------------------------- local
def note_title(note: Note) -> str:
    stem = note.path.stem
    aliases = note.get(P["aliases"])
    if isinstance(aliases, str):
        aliases = [aliases]
    for a in aliases or []:
        a = str(a)
        if a and stem.startswith(sanitize(a)):
            return a.strip()
    return stem.strip()


def _as_list(v: Any) -> list:
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return [x for x in v if x is not None and str(x).strip() != ""]
    return [v]


def _resolve_links(values: Any, ctx: Ctx, what: str, note: Note) -> tuple[list[str], list[Any]]:
    """Return (resolved task ids, unresolved raw values)."""
    ids, unresolved = [], []
    for v in _as_list(values):
        p = parse_link(v)
        tid = None
        if p and p[0] == "id":
            tid = p[1]
        elif p and p[0] == "name":
            tid = ctx.id_for_stem(p[1])
        if tid:
            ids.append(tid)
        else:
            unresolved.append(v)
    return sorted(set(ids)), unresolved


def local_canon(note: Note, ctx: Ctx, checklist_names: set[str], space_status_map: dict | None = None) -> dict:
    body = parse_body(note.body, checklist_names | {ctx.cfg.layout.checklist_heading})
    parent_ids, _ = _resolve_links(note.get(P["parent"]), ctx, "parent", note)
    status = note.get(P["status"])
    assignees = []
    for a in _as_list(note.get(P["assignees"])):
        p = parse_link(a)
        name = p[1] if p and p[0] == "name" else str(a)
        mid = ctx.person_id(name) if ctx.person_id else ctx.members_by_name.get(name.casefold())
        assignees.append(ctx.members_by_id.get(mid, name) if mid else name)
    tags = sorted({str(t).lstrip("#").casefold() for t in _as_list(note.get(P["tags"]))})
    return {
        "name": note_title(note),
        "status": ctx.status_to_remote(status, space_status_map) if status not in (None, "") else None,
        "priority": ctx.priority_to_canon(note.get(P["priority"])),
        "assignees": sorted(set(assignees)),
        "tags": tags,
        "start": norm_date(note.get(P["start"])),
        "due": norm_date(note.get(P["due"])),
        "completed": norm_date(note.get(P["completed"])),
        "parent": parent_ids[0] if parent_ids else None,
        "blocked_by": _resolve_links(note.get(P["blocked_by"]), ctx, "blocked_by", note)[0],
        "blocking": _resolve_links(note.get(P["blocking"]), ctx, "blocking", note)[0],
        "links": _resolve_links(note.get(P["links"]), ctx, "links", note)[0],
        "description": body.description,
        "checklists": [c.to_dict() for c in body.checklists],
        "archived": note.get(P["archived"]) is True or str(note.get(P["archived"])).lower() == "true",
    }


# ------------------------------------------------------------ write local
def _link_value(tid: str, ctx: Ctx) -> str:
    stem = ctx.stem_for_id(tid)
    return wikilink(stem) if stem else f"https://app.clickup.com/t/{tid}"


def apply_to_note(note: Note, changes: dict, ctx: Ctx, *, space_status_map: dict | None = None, all_fields: bool = False) -> bool:
    """Write canonical field values into the note. Returns True if the file changed."""
    changed = False
    body_fields = {"description", "checklists"}
    for f, v in changes.items():
        if f in body_fields or f == "name":
            continue
        key = P.get(f)
        if key is None:
            continue
        if f == "status":
            val: Any = ctx.status_to_local(v, space_status_map) if v else None
        elif f == "priority":
            val = ctx.priority_to_local(v)
        elif f in ("start", "due", "completed", "created"):
            val = DateStr(v) if v else None
        elif f == "parent":
            val = _link_value(v, ctx) if v else None
        elif f in ("blocked_by", "blocking", "links"):
            # keep values we couldn't resolve (links to notes outside the sync)
            _, unresolved = _resolve_links(note.get(key), ctx, f, note)
            val = [_link_value(t, ctx) for t in v] + unresolved
        elif f == "assignees":
            val = [ctx.person_link(n) for n in v]
        elif f == "tags":
            val = list(v)
        elif f == "archived":
            continue  # represented by the note's location (the list's archive folder)
        else:
            val = v
        empty = val is None or val == []
        if empty and key not in note:
            continue  # don't add empty properties
        changed |= note.set(key, val)
    if body_fields & changes.keys():
        body = parse_body(note.body, {c["name"] for c in changes.get("checklists", [])} | {ctx.cfg.layout.checklist_heading})
        from .notes.body import render_body

        desc = changes.get("description", body.description)
        cls = changes.get("checklists")
        checklists = [Checklist.from_dict(c) for c in cls] if cls is not None else body.checklists
        new_body = render_body(desc, checklists, body.conflicts)
        if new_body != note.body and normalize_md(new_body) != normalize_md(note.body):
            note.body = new_body
            changed = True
    return changed


# ---------------------------------------------------------- write remote
def remote_update_payload(changes: dict, ctx: Ctx, space_status_map: dict | None = None) -> dict:
    """Payload for PUT /task/{id} covering simple fields."""
    body: dict[str, Any] = {}
    if "name" in changes:
        body["name"] = changes["name"]
    if "status" in changes and changes["status"]:
        body["status"] = changes["status"]
    if "priority" in changes:
        body["priority"] = PRIORITY_IDS.get(changes["priority"]) if changes["priority"] else None
    for f, key in (("start", "start_date"), ("due", "due_date")):
        if f in changes:
            ms, has_time = date_to_ms(changes[f], ctx.tz)
            body[key] = ms
            body[f"{key}_time"] = has_time
    if "description" in changes:
        body["markdown_content"] = changes["description"] or ""
    if "archived" in changes:
        body["archived"] = bool(changes["archived"])
    return body
