"""ClickUp Docs <-> Markdown pages.

Layout: <space|folder|list dir>/<docs_dir>/<Doc name>/<Page>.md, nested pages in <Page>/<Child>.md.
Docs at the workspace level go in <vault>/<docs_dir>/<Doc name>/.
Each page note carries clickup_doc_id and clickup_page_id. Name and content merge three-way with
the same dual-base scheme as tasks. Deletions are not propagated in either direction (logged only).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .api.client import ClickUpError
from .naming import sanitize
from .notes.body import normalize_md
from .notes.note import Note

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("clickup_sync")

PARENT_TYPES = {"space": 4, "folder": 5, "list": 6}
WORKSPACE_TYPES = (7, 12)


def _walk_pages(pages: list[dict], parent: dict | None = None):
    for p in pages or []:
        yield p, parent
        yield from _walk_pages(p.get("pages") or [], p)


def _page_title(note: Note) -> str:
    al = note.get("aliases")
    stem = note.path.stem
    if isinstance(al, list):
        for a in al:
            if a and stem.startswith(sanitize(str(a))):
                return str(a)
    return stem


def sync_docs(engine: "Engine", pull: bool, push: bool) -> None:
    cfg = engine.cfg
    ws = engine.team
    docs_dir = cfg.layout.docs_dir
    by_container = {c.cid: c for c in engine.containers.values()}
    remote_docs = []
    for d in engine.client.iter_docs(ws):
        if d.get("deleted") or d.get("archived"):
            continue
        par = d.get("parent") or {}
        ptype = par.get("type")
        c = by_container.get(str(par.get("id")))
        if c is not None and PARENT_TYPES.get(c.kind) == ptype:
            base_dir = f"{c.rel}/{docs_dir}"
            can_pull, can_push = c.can_pull, c.can_push
        elif ptype in WORKSPACE_TYPES and cfg.spaces == "all":
            base_dir = docs_dir
            can_pull = can_push = True
        else:
            continue
        remote_docs.append((d, base_dir, can_pull and pull, can_push and push))

    # index local page notes by page id, and doc dirs by doc id
    page_rel: dict[str, str] = {}
    doc_dir: dict[str, str] = {}
    local_pages: list[str] = []
    for rel in list(engine.index.notes):
        parts = Path(rel).parts
        if docs_dir not in parts:
            continue
        local_pages.append(rel)
        n = engine.index.note(rel)
        if n is None:
            continue
        pid, did = n.get("clickup_page_id"), n.get("clickup_doc_id")
        if pid:
            page_rel[str(pid)] = rel
        if did:
            i = parts.index(docs_dir)
            doc_dir.setdefault(str(did), Path(*parts[: i + 2]).as_posix())
    for row in engine.db.all("doc"):
        if row.path and (engine.root / row.path).is_dir():
            doc_dir.setdefault(row.cid, row.path)

    seen_pages: set[str] = set()
    for d, base_dir, can_pull, can_push in remote_docs:
        did = d["id"]
        try:
            pages = engine.client.doc_pages(ws, did)
        except ClickUpError as e:
            log.warning('doc "%s" (%s): cannot read pages (%s); skipping', d.get("name"), did, e.status)
            continue
        if isinstance(pages, dict):
            pages = pages.get("pages") or []
        ddir = doc_dir.get(did)
        if ddir is None:
            if not can_pull:
                continue
            ddir = f"{base_dir}/{sanitize(d.get('name') or 'Untitled')}"
            n = 2
            while (engine.root / ddir).exists():
                ddir = f"{base_dir}/{sanitize(d.get('name') or 'Untitled')} ({n})"
                n += 1
            engine.writer.mkdir(ddir)
            engine.act('create folder "%s" for doc "%s"', ddir, d.get("name"))
        doc_dir[did] = ddir
        engine.db.update("doc", did, path=ddir)
        for page, parent in _walk_pages(pages):
            pid = page["id"]
            seen_pages.add(pid)
            _sync_page(engine, d, ddir, page, parent, page_rel, can_pull, can_push)

    # new local pages
    if push:
        dir_to_doc = {v: k for k, v in doc_dir.items()}
        for rel in sorted(local_pages):
            n = engine.index.note(rel)
            if n is None or n.get("clickup_page_id") or n.get("sync") is False:
                continue
            parts = Path(rel).parts
            i = parts.index(docs_dir)
            if len(parts) < i + 3:
                continue  # a loose file directly in Docs/
            ddir = Path(*parts[: i + 2]).as_posix()
            did = dir_to_doc.get(ddir)
            container_rel = Path(*parts[:i]).as_posix() if i else ""
            c = next((c for c in engine.containers.values() if c.rel == container_rel), None)
            if c is not None and not c.can_push:
                continue
            if c is None and container_rel:
                continue
            if did is None:
                parent = {"id": c.cid, "type": PARENT_TYPES[c.kind]} if c else {"id": ws, "type": 12}
                name = Path(ddir).name
                try:
                    r = engine.client.request("POST", f"workspaces/{ws}/docs", version=3, json={"name": name, "parent": parent, "create_page": False})
                except ClickUpError as e:
                    log.error('cannot create doc "%s": %s', name, e)
                    continue
                did = r["id"]
                engine.act('create doc "%s" -> %s', name, did)
                engine.stats["docs created"] += 1
                dir_to_doc[ddir] = did
                doc_dir[did] = ddir
                engine.db.update("doc", did, path=ddir)
            # nested page: <Parent>/<Child>.md -> parent page note <Parent>.md beside the folder
            parent_pid = None
            rel_in_doc = Path(*parts[i + 2:])
            if len(rel_in_doc.parts) > 1:
                parent_note_rel = f"{ddir}/{Path(*rel_in_doc.parts[:-1]).as_posix()}.md"
                pn = engine.index.note(parent_note_rel) if parent_note_rel in engine.index.notes else None
                parent_pid = str(pn.get("clickup_page_id")) if pn is not None and pn.get("clickup_page_id") else None
            title = _page_title(n)
            content = normalize_md(n.body)
            payload: dict[str, Any] = {"name": title, "content": content, "content_format": "text/md"}
            if parent_pid:
                payload["parent_page_id"] = parent_pid
            try:
                r = engine.client.request("POST", f"workspaces/{ws}/docs/{did}/pages", version=3, json=payload)
            except ClickUpError as e:
                log.error("%s: cannot create page: %s", rel, e)
                continue
            pid = r["id"]
            engine.act('create doc page "%s" -> %s', rel, pid)
            engine.stats["pages created"] += 1
            n.set("clickup_doc_id", did)
            n.set("clickup_page_id", pid)
            h = engine.writer.write_note(n, rel, "(link page)")
            if not engine.cfg.dry_run:
                fresh = engine.client.get(f"workspaces/{ws}/docs/{did}/pages/{pid}", version=3, params={"content_format": "text/md"})
                engine.db.put("page", pid, path=rel, base={"name": {"l": title, "r": fresh.get("name")}, "content": {"l": content, "r": normalize_md(fresh.get("content") or "")}}, file_hash=h)


def _sync_page(engine: "Engine", d: dict, ddir: str, page: dict, parent: dict | None, page_rel: dict, can_pull: bool, can_push: bool) -> None:
    ws = engine.team
    pid = page["id"]
    rname = (page.get("name") or "Untitled").strip()
    rcontent = normalize_md(page.get("content") or "")
    rel = page_rel.get(pid)
    row = engine.db.get("page", pid)
    if rel is None:
        if row and row.base:
            log.info("doc page %s: local note was deleted; not deleting the page in ClickUp", pid)
            return
        if not can_pull:
            return
        # parent page directory
        sub = ""
        if parent is not None and parent["id"] in page_rel:
            prel = page_rel[parent["id"]]
            sub = Path(prel).with_suffix("").as_posix()[len(ddir) + 1:] + "/"
        stem = sanitize(rname)
        rel = f"{ddir}/{sub}{stem}.md"
        n = 2
        while rel in engine.index.notes or (engine.root / rel).exists():
            rel = f"{ddir}/{sub}{stem} ({n}).md"
            n += 1
        note = Note.new(Path(rel))
        if engine.cfg.layout.doc_type:
            note.set("type", engine.cfg.layout.doc_type)
        if stem != rname:
            note.set("aliases", [rname])
        note.set("clickup_doc_id", d["id"])
        note.set("clickup_page_id", pid)
        note.set("clickup_url", f"https://app.clickup.com/{ws}/v/dc/{d['id']}/{pid}")
        note.body = rcontent + "\n" if rcontent else ""
        h = engine.writer.write_note(note, rel, "(new page)")
        engine.index.add(rel)
        engine.index._cache[rel] = note
        page_rel[pid] = rel
        engine.act('create note "%s" from doc page %s', rel, pid)
        engine.stats["pages pulled"] += 1
        if not engine.cfg.dry_run:
            engine.db.put("page", pid, path=rel, base={"name": {"l": rname, "r": rname}, "content": {"l": normalize_md(note.body), "r": rcontent}}, file_hash=h)
        return
    note = engine.index.note(rel)
    if note is None:
        return
    if row and row.file_hash == note.raw_hash and row.base and row.base["name"]["r"] == rname and row.base["content"]["r"] == rcontent:
        return
    lname, lcontent = _page_title(note), normalize_md(note.body)
    base = row.base if row else None
    push: dict[str, Any] = {}
    pull: dict[str, Any] = {}
    for f, lv, rv in (("name", lname, rname), ("content", lcontent, rcontent)):
        if base is None:
            if lv != rv:
                if f == "content" and not lv:
                    pull[f] = rv
                elif f == "content" and not rv:
                    push[f] = lv
                else:
                    log.warning("%s: page %s differs from ClickUp with no sync history; keeping both as is", rel, f)
            continue
        lchg, rchg = lv != base[f]["l"], rv != base[f]["r"]
        if lchg and rchg and lv != rv:
            if f == "content":
                log.warning("%s: page content changed on both sides; keeping the vault version, not pushing", rel)
                continue
            push[f] = lv
        elif lchg and lv != rv and can_push:
            push[f] = lv
        elif rchg and lv != rv and can_pull:
            pull[f] = rv
    fresh_name, fresh_content = rname, rcontent
    if push and can_push:
        payload: dict[str, Any] = {"content_format": "text/md"}
        if "name" in push:
            payload["name"] = push["name"]
        if "content" in push:
            payload["content"] = push["content"]
            payload["content_edit_mode"] = "replace"
        try:
            engine.client.request("PUT", f"workspaces/{ws}/docs/{d['id']}/pages/{pid}", version=3, json=payload)
            engine.act('update doc page "%s" in ClickUp: %s', rel, ", ".join(sorted(push)))
            engine.stats["pages pushed"] += 1
            if not engine.cfg.dry_run:
                fresh = engine.client.get(f"workspaces/{ws}/docs/{d['id']}/pages/{pid}", version=3, params={"content_format": "text/md"})
                fresh_name, fresh_content = (fresh.get("name") or "").strip(), normalize_md(fresh.get("content") or "")
        except ClickUpError as e:
            log.error("%s: page push failed: %s", rel, e)
            return
    h = note.raw_hash
    if pull:
        if "content" in pull:
            note.body = pull["content"] + "\n" if pull["content"] else ""
        if "name" in pull:
            if sanitize(pull["name"]) != pull["name"]:
                note.set("aliases", [pull["name"]])
        h = engine.writer.write_note(note, rel, "(page pull)")
        if "name" in pull and sanitize(pull["name"]) != note.path.stem:
            new_rel = f"{Path(rel).parent.as_posix()}/{sanitize(pull['name'])}.md"
            if not (engine.root / new_rel).exists():
                engine.writer.move(rel, new_rel)
                engine.index.remove(rel)
                engine.index.add(new_rel)
                rel = new_rel
        engine.act('update note "%s" from doc page: %s', rel, ", ".join(sorted(pull)))
        engine.stats["pages pulled"] += 1
    if engine.cfg.dry_run:
        return
    engine.db.put(
        "page", pid, path=rel, file_hash=h,
        base={"name": {"l": _page_title(note) if not pull.get("name") else pull["name"], "r": fresh_name}, "content": {"l": normalize_md(note.body), "r": fresh_content}},
    )
