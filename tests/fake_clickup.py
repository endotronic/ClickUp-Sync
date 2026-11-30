"""In-memory fake of the ClickUp endpoints the sync uses, served through httpx.MockTransport."""

from __future__ import annotations

import itertools
import json
import re
import time
import uuid

import httpx

TEAM = "900"
USER = {"id": 1, "username": "Test User", "email": "test@example.com", "timezone": "UTC"}


def _lossy(md: str) -> str:
    """Mimic ClickUp re-rendering markdown: '- ' bullets come back as '*   '."""
    return re.sub(r"^(\s*)- (?!\[)", r"\1*   ", md, flags=re.M)


class FakeClickUp:
    def __init__(self):
        self.ids = itertools.count(1000)
        self.now = int(time.time() * 1000)
        self.spaces: dict[str, dict] = {}
        self.folders: dict[str, dict] = {}
        self.lists: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}
        self.deps: list[dict] = []  # {task_id, depends_on}
        self.links: set[frozenset] = set()
        self.calls: list[tuple[str, str]] = []
        self.deleted_lists: dict[str, dict] = {}
        self.grouping = "status"
        self.webhooks: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}
        self.pages: dict[str, dict] = {}
        self.statuses = [
            {"status": "to do", "type": "open", "orderindex": 0},
            {"status": "in progress", "type": "custom", "orderindex": 1},
            {"status": "complete", "type": "closed", "orderindex": 2},
        ]

    # ------------------------------------------------------------- helpers
    def nid(self) -> str:
        return str(next(self.ids))

    def tick(self) -> int:
        self.now += 1000
        return self.now

    def add_space(self, name: str) -> str:
        sid = self.nid()
        self.spaces[sid] = {"id": sid, "name": name, "statuses": self.statuses}
        return sid

    def add_list(self, space_id: str, name: str, folder_id: str | None = None, content: str = "") -> str:
        lid = self.nid()
        self.lists[lid] = {"id": lid, "name": name, "space": {"id": space_id}, "folder": {"id": folder_id} if folder_id else None, "content": content}
        return lid

    def add_doc(self, name: str, parent: dict, archived: bool = False) -> str:
        did = "d" + self.nid()
        self.docs[did] = {"id": did, "name": name, "parent": parent, "archived": archived, "deleted": False, "date_updated": self.tick()}
        return did

    def add_page(self, did: str, name: str, content: str = "") -> str:
        pid = "p" + self.nid()
        self.pages[pid] = {"id": pid, "doc_id": did, "name": name, "content": content, "pages": []}
        self.docs[did]["date_updated"] = self.tick()
        return pid

    def add_folder(self, space_id: str, name: str) -> str:
        fid = self.nid()
        self.folders[fid] = {"id": fid, "name": name, "space": {"id": space_id}, "hidden": False}
        return fid

    def add_task(self, list_id: str, name: str, **kw) -> str:
        tid = "t" + self.nid()
        status = kw.pop("status", "to do")
        self.tasks[tid] = {
            "id": tid,
            "name": name,
            "status": self._status(status),
            "priority": None,
            "assignees": [],
            "tags": [],
            "start_date": None,
            "due_date": None,
            "date_created": str(self.now),
            "date_updated": str(self.tick()),
            "date_closed": None,
            "parent": None,
            "list": {"id": list_id},
            "markdown_description": "",
            "checklists": [],
            "attachments": [],
            "archived": False,
            "orderindex": str(len(self.tasks)),
            "url": f"https://app.clickup.com/t/{tid}",
        }
        self._apply(self.tasks[tid], kw)
        return tid

    def _status(self, name: str) -> dict:
        for s in self.statuses:
            if s["status"] == name.casefold():
                return dict(s)
        raise ValueError(name)

    def _apply(self, t: dict, body: dict) -> None:
        for k, v in body.items():
            if k == "name":
                t["name"] = v
            elif k == "status":
                t["status"] = self._status(v)
                t["date_closed"] = str(self.now) if t["status"]["type"] == "closed" else None
            elif k == "priority":
                names = {1: "urgent", 2: "high", 3: "normal", 4: "low"}
                t["priority"] = {"id": str(v), "priority": names[int(v)]} if v else None
            elif k in ("due_date", "start_date"):
                t[k] = str(v) if v else None
            elif k in ("due_date_time", "start_date_time"):
                t[k] = v
            elif k in ("markdown_content", "markdown_description"):
                t["markdown_description"] = _lossy(v or "")
            elif k == "parent":
                t["parent"] = v
            elif k == "tags":
                t["tags"] = [{"name": x} for x in v]
            elif k == "assignees":
                if isinstance(v, dict):
                    ids = {a["id"] for a in t["assignees"]}
                    ids |= set(v.get("add", []))
                    ids -= set(v.get("rem", []))
                    t["assignees"] = [dict(USER) for i in ids if i == USER["id"]]
                else:
                    t["assignees"] = [dict(USER) for i in v if i == USER["id"]]
            elif k == "archived":
                t["archived"] = v
            elif k == "checklists":
                t["checklists"] = v
        t["date_updated"] = str(self.tick())

    def _task_out(self, t: dict) -> dict:
        out = json.loads(json.dumps(t))
        tid = t["id"]
        out["dependencies"] = [
            {"task_id": d["task_id"], "depends_on": d["depends_on"], "type": 1}
            for d in self.deps
            if tid in (d["task_id"], d["depends_on"])
        ]
        out["linked_tasks"] = [
            {"task_id": tid, "link_id": next(iter(pair - {tid}))} for pair in self.links if tid in pair
        ]
        return out

    def find_checklist(self, cid: str) -> tuple[dict, dict]:
        for t in self.tasks.values():
            for cl in t["checklists"]:
                if cl["id"] == cid:
                    return t, cl
        raise KeyError(cid)

    # ------------------------------------------------------------- routing
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        m = re.match(r"^/api/v(\d)/(.*)$", path)
        assert m, path
        ver, p = m.group(1), m.group(2)
        method = request.method
        self.calls.append((method, p))
        body = json.loads(request.content) if request.content and request.headers.get("content-type", "").startswith("application/json") else {}
        q = dict(request.url.params)

        def ok(d, status=200):
            return httpx.Response(status, json=d, headers={"x-ratelimit-remaining": "99", "x-ratelimit-reset": str(int(time.time()) + 60)})

        def err(status, msg, code="X"):
            return httpx.Response(status, json={"err": msg, "ECODE": code})

        if ver == "3":
            if re.match(r"workspaces/\d+/docs$", p):
                if method == "POST":
                    did = self.add_doc(body["name"], body["parent"])
                    return ok(self.docs[did])
                arch = q.get("archived") == "true"
                return ok({"docs": [d for d in self.docs.values() if bool(d.get("archived")) == arch], "next_cursor": ""})
            if m2 := re.match(r"workspaces/\d+/docs/([^/]+)/pages$", p):
                d = self.docs[m2.group(1)]
                if method == "POST":
                    pid = self.add_page(d["id"], body["name"], body.get("content", ""))
                    return ok(self.pages[pid])
                return ok([dict(x) for x in self.pages.values() if x["doc_id"] == d["id"]])
            if m2 := re.match(r"workspaces/\d+/docs/([^/]+)/pages/([^/]+)$", p):
                pg = self.pages[m2.group(2)]
                if method == "PUT":
                    pg.update({k: v for k, v in body.items() if k in ("name", "content")})
                    self.docs[pg["doc_id"]]["date_updated"] = self.tick()
                return ok(pg)
            m2 = re.match(r"workspaces/\d+/tasks/([^/]+)/home_list/([^/]+)$", p)
            if m2 and method == "PUT":
                t = self.tasks[m2.group(1)]
                t["list"] = {"id": m2.group(2)}
                t["date_updated"] = str(self.tick())
                return ok({})
            return err(404, "nope")

        if p == "user":
            return ok({"user": USER})
        if p == "team":
            return ok({"teams": [{"id": TEAM, "name": "Fake", "members": [{"user": USER}]}]})
        arch = q.get("archived") == "true"
        if p == f"team/{TEAM}/space":
            if method == "POST":
                sid = self.add_space(body["name"])
                return ok(self.spaces[sid])
            return ok({"spaces": [x for x in self.spaces.values() if bool(x.get("archived")) == arch]})
        if m2 := re.match(r"(space|folder)/([^/]+)$", p):
            coll = self.spaces if m2.group(1) == "space" else self.folders
            if m2.group(2) not in coll:
                return err(404, "not found", "SUBCAT_001")
            if method == "DELETE":
                del coll[m2.group(2)]
                return ok({})
            return ok(coll[m2.group(2)])
        if p == f"team/{TEAM}/webhook":
            if method == "POST":
                wid = "w" + self.nid()
                w = {"id": wid, "endpoint": body["endpoint"], "events": body["events"], "health": {"status": "active", "fail_count": 0}, "secret": "sec-" + wid}
                self.webhooks[wid] = w
                return ok({"id": wid, "webhook": w})
            return ok({"webhooks": [{k: v for k, v in w.items() if k != "secret"} for w in self.webhooks.values()]})
        if m2 := re.match(r"webhook/([^/]+)$", p):
            self.webhooks.pop(m2.group(1), None)
            return ok({})
        if p == f"team/{TEAM}/task":
            gt = int(q.get("date_updated_gt") or 0)
            ts = [self._task_out(t) for t in self.tasks.values() if int(t["date_updated"]) > gt and bool(t["archived"]) == arch]
            for t in ts:
                t.pop("attachments", None)
            return ok({"tasks": ts, "last_page": True})
        if m2 := re.match(r"space/([^/]+)/folder$", p):
            if method == "POST":
                fid = self.add_folder(m2.group(1), body["name"])
                return ok(self.folders[fid])
            fs = [dict(f) for f in self.folders.values() if f["space"]["id"] == m2.group(1) and bool(f.get("archived")) == arch]
            return ok({"folders": fs})
        if m2 := re.match(r"space/([^/]+)/list$", p):
            if method == "POST":
                lid = self.add_list(m2.group(1), body["name"], content=body.get("markdown_content", ""))
                return ok(self.lists[lid])
            return ok({"lists": [l for l in self.lists.values() if l["space"]["id"] == m2.group(1) and not l.get("folder") and bool(l.get("archived")) == arch]})
        if m2 := re.match(r"folder/([^/]+)/list$", p):
            if method == "POST":
                f = self.folders[m2.group(1)]
                lid = self.add_list(f["space"]["id"], body["name"], m2.group(1), content=body.get("markdown_content", ""))
                return ok(self.lists[lid])
            return ok({"lists": [l for l in self.lists.values() if (l.get("folder") or {}).get("id") == m2.group(1) and bool(l.get("archived")) == arch]})
        if m2 := re.match(r"list/([^/]+)$", p):
            if m2.group(1) in self.deleted_lists:
                return ok(dict(self.deleted_lists[m2.group(1)], deleted=True))
            l = self.lists[m2.group(1)]
            if method == "DELETE":
                self.deleted_lists[l["id"]] = self.lists.pop(l["id"])
                for tid in [t for t, x in self.tasks.items() if x["list"]["id"] == l["id"]]:
                    del self.tasks[tid]
                return ok({})
            if method == "PUT":
                if "archived" in body:
                    l["archived"] = body["archived"]
                if "markdown_content" in body:
                    l["content"] = _lossy(body["markdown_content"])
                if "name" in body:
                    l["name"] = body["name"]
            return ok(l)
        if m2 := re.match(r"list/([^/]+)/view$", p):
            v = {"id": f"v-{m2.group(1)}", "name": "List", "type": "list", "grouping": {"field": self.grouping, "dir": 1, "ignore": False}, "settings": {"show_subtasks": 1, "show_closed_subtasks": False}}
            return ok({"required_views": {"list": v}, "views": []})
        if m2 := re.match(r"view/v-([^/]+)/task$", p):
            lid = m2.group(1)
            order = {s["status"]: i for i, s in enumerate(self.statuses)}
            ts = [t for t in self.tasks.values() if t["list"]["id"] == lid and not t["archived"] and not t["parent"] and t["status"]["type"] != "closed"]
            ts.sort(key=lambda t: (order[t["status"]["status"]] if self.grouping == "status" else 0, float(t["orderindex"])))
            return ok({"tasks": [self._task_out(t) for t in ts], "last_page": True})
        if m2 := re.match(r"list/([^/]+)/task$", p):
            lid = m2.group(1)
            if method == "POST":
                if "status" in body:
                    try:
                        self._status(body["status"])
                    except ValueError:
                        return err(400, "Status does not exist", "CRTSK_001")
                tid = self.add_task(lid, body.pop("name"), **body)
                return ok(self._task_out(self.tasks[tid]))
            ts = [self._task_out(t) for t in self.tasks.values() if t["list"]["id"] == lid and bool(t["archived"]) == arch]
            if q.get("date_updated_gt"):
                ts = [t for t in ts if int(t["date_updated"]) > int(q["date_updated_gt"])]
            for t in ts:
                t.pop("attachments", None)  # like the real list endpoint
            return ok({"tasks": ts, "last_page": True})
        if m2 := re.match(r"task/([^/]+)$", p):
            tid = m2.group(1)
            if tid not in self.tasks:
                return err(404, "Task not found", "ITEM_013")
            t = self.tasks[tid]
            if method == "PUT":
                self._apply(t, body)
            elif method == "DELETE":
                del self.tasks[tid]
                return ok({})
            return ok(self._task_out(t))
        if m2 := re.match(r"task/([^/]+)/tag/(.+)$", p):
            t = self.tasks[m2.group(1)]
            name = m2.group(2)
            if method == "POST" and name not in [x["name"] for x in t["tags"]]:
                t["tags"].append({"name": name})
            elif method == "DELETE":
                t["tags"] = [x for x in t["tags"] if x["name"] != name]
            t["date_updated"] = str(self.tick())
            return ok({})
        if m2 := re.match(r"task/([^/]+)/dependency$", p):
            tid = m2.group(1)
            src = body if method == "POST" else q
            if "depends_on" in src:
                d = {"task_id": tid, "depends_on": src["depends_on"]}
            else:
                d = {"task_id": src["dependency_of"], "depends_on": tid}
            if method == "POST":
                self.deps.append(d)
            else:
                self.deps = [x for x in self.deps if x != d]
            for x in (d["task_id"], d["depends_on"]):
                self.tasks[x]["date_updated"] = str(self.tick())
            return ok({})
        if m2 := re.match(r"task/([^/]+)/link/([^/]+)$", p):
            pair = frozenset((m2.group(1), m2.group(2)))
            if method == "POST":
                self.links.add(pair)
            else:
                self.links.discard(pair)
            for x in pair:
                self.tasks[x]["date_updated"] = str(self.tick())
            return ok({})
        if m2 := re.match(r"task/([^/]+)/checklist$", p):
            t = self.tasks[m2.group(1)]
            cl = {"id": str(uuid.uuid4()), "name": body["name"], "orderindex": len(t["checklists"]), "items": []}
            t["checklists"].append(cl)
            t["date_updated"] = str(self.tick())
            return ok({"checklist": cl})
        if m2 := re.match(r"checklist/([^/]+)$", p):
            t, cl = self.find_checklist(m2.group(1))
            t["checklists"].remove(cl)
            t["date_updated"] = str(self.tick())
            return ok({})
        if m2 := re.match(r"checklist/([^/]+)/checklist_item$", p):
            t, cl = self.find_checklist(m2.group(1))
            it = {"id": str(uuid.uuid4()), "name": body["name"], "resolved": False, "parent": None, "orderindex": len(cl["items"]), "children": []}
            cl["items"].append(it)
            t["date_updated"] = str(self.tick())
            return ok({"checklist": cl})
        if m2 := re.match(r"checklist/([^/]+)/checklist_item/([^/]+)$", p):
            t, cl = self.find_checklist(m2.group(1))
            it = next(i for i in cl["items"] if i["id"] == m2.group(2))
            if method == "DELETE":
                cl["items"] = [i for i in cl["items"] if i["id"] != it["id"] and i.get("parent") != it["id"]]
            else:
                for k in ("name", "resolved", "parent"):
                    if k in body:
                        it[k] = body[k]
            t["date_updated"] = str(self.tick())
            return ok({"checklist": cl})
        if m2 := re.match(r"task/([^/]+)/attachment$", p):
            t = self.tasks[m2.group(1)]
            name = re.search(rb'filename="([^"]+)"', request.content).group(1).decode()
            a = {"id": str(uuid.uuid4()), "title": name, "url": f"https://files.example/{name}", "extension": name.rsplit(".", 1)[-1]}
            t["attachments"].append(a)
            t["date_updated"] = str(self.tick())
            return ok(a)
        return err(404, f"unhandled {method} {p}")

    def transport(self) -> httpx.MockTransport:
        def h(request: httpx.Request) -> httpx.Response:
            if request.url.host == "files.example":
                return httpx.Response(200, content=b"file:" + request.url.path.encode())
            return self.handler(request)

        return httpx.MockTransport(h)
