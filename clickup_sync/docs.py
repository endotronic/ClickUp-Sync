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
from .notes.note import Note, file_hash
from .vault import VaultIndex, name_taken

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


def _doc_dir_len(parts: tuple, docs_dir: str, archive_dir: str) -> int | None:
    """Number of path parts that make up the doc directory: .../Docs/<Doc> or .../Docs/_archive/<Doc>."""
    if docs_dir not in parts:
        return None
    i = parts.index(docs_dir)
    k = i + 3 if len(parts) > i + 1 and parts[i + 1] == archive_dir else i + 2
    return k if len(parts) > k else None  # there must be a page file below the doc dir


def sync_docs(engine: "Engine", pull: bool, push: bool) -> None:
    cfg = engine.cfg
    ws = engine.team
    docs_dir = cfg.layout.docs_dir
    arch = cfg.layout.archive_dir
    by_container = {c.cid: c for c in engine.containers.values()}
    tree_tasks = engine._tree.tasks if engine._tree is not None else {}
    ws_mode = cfg.workspace_docs if cfg.workspace_docs != "auto" else (cfg.default_mode if cfg.spaces == "all" else "off")
    remote_docs = []
    listings = [False, True] if cfg.layout.include_archived else [False]
    seen_docs: set[str] = set()
    for archived in listings:
        for d in engine.client.iter_docs(ws, archived=archived):
            if d.get("deleted") or d["id"] in seen_docs:
                continue
            seen_docs.add(d["id"])
            par = d.get("parent") or {}
            ptype, pid = par.get("type"), str(par.get("id"))
            c = by_container.get(pid)
            if ptype == 1 and pid in tree_tasks:
                # a doc attached to a task: it lives with the task's list
                c = by_container.get((tree_tasks[pid].get("list") or {}).get("id"))
                if c is None:
                    continue
            elif not (c is not None and PARENT_TYPES.get(c.kind) == ptype):
                c = None
            if c is not None:
                base_dir = f"{c.rel}/{docs_dir}"
                can_pull, can_push = c.can_pull, c.can_push
            elif ptype in WORKSPACE_TYPES and ws_mode != "off":
                base_dir = docs_dir
                can_pull, can_push = ws_mode in ("two_way", "pull_only"), ws_mode in ("two_way", "push_only")
            else:
                continue
            if d.get("archived"):
                base_dir = f"{base_dir}/{arch}"  # ClickUp's API cannot archive docs: pull only
            remote_docs.append((d, base_dir, can_pull and pull, can_push and push))

    # index local page notes by page id, and doc dirs by doc id
    page_rel: dict[str, str] = {}
    doc_dir: dict[str, str] = {}
    local_pages: list[str] = []
    for rel in list(engine.index.notes):
        parts = Path(rel).parts
        k = _doc_dir_len(parts, docs_dir, arch)
        if k is None:
            continue
        local_pages.append(rel)
        n = engine.index.note(rel)
        if n is None:
            continue
        pid, did = n.get("clickup_page_id"), n.get("clickup_doc_id")
        if pid:
            page_rel[str(pid)] = rel
        if did:
            doc_dir.setdefault(str(did), Path(*parts[:k]).as_posix())
    for row in engine.db.all("doc"):
        if row.path and (engine.root / row.path).is_dir():
            doc_dir.setdefault(row.cid, row.path)

    def local_state(ddir: str) -> dict[str, str]:
        """Hashes of the files under a doc folder, read from disk."""
        out = {}
        root = engine.root / ddir
        if root.is_dir():
            for p in root.rglob("*.md"):
                try:
                    out[p.relative_to(engine.root).as_posix()] = file_hash(p.read_bytes())
                except OSError:
                    pass
        return out

    for d, base_dir, can_pull, can_push in remote_docs:
        did = d["id"]
        ddir = doc_dir.get(did)
        # archived/unarchived in ClickUp, or moved: the doc folder follows ClickUp
        if ddir is not None and str(Path(ddir).parent.as_posix()) != base_dir and can_pull:
            new = f"{base_dir}/{Path(ddir).name}"
            if not (engine.root / new).exists():
                engine.writer.move(ddir, new)
                engine.act('move "%s" -> "%s" (doc %s)', ddir, new, "archived" if d.get("archived") else "moved")
                for pid_, r in list(page_rel.items()):
                    if r.startswith(ddir + "/"):
                        page_rel[pid_] = new + r[len(ddir):]
                engine.index = VaultIndex.scan(engine.root)
                local_pages = [new + r[len(ddir):] if r.startswith(ddir + "/") else r for r in local_pages]
                ddir = new
                engine.db.update("doc", did, path=ddir)
        row = engine.db.get("doc", did)
        if (
            ddir is not None
            and row is not None
            and (row.extra or {}).get("updated") == d.get("date_updated")
            and (row.extra or {}).get("files") == local_state(ddir)
        ):
            continue  # nothing changed on either side
        try:
            pages = engine.client.doc_pages(ws, did)
        except ClickUpError as e:
            log.warning('doc "%s" (%s): cannot read pages (%s); skipping', d.get("name"), did, e.status)
            continue
        if isinstance(pages, dict):
            pages = pages.get("pages") or []
        if ddir is None:
            if not can_pull:
                continue
            ddir = f"{base_dir}/{sanitize(d.get('name') or 'Untitled')}"
            n = 2
            while name_taken(engine.root / base_dir, Path(ddir).name):
                ddir = f"{base_dir}/{sanitize(d.get('name') or 'Untitled')} ({n})"
                n += 1
            engine.writer.mkdir(ddir)
            engine.act('create folder "%s" for doc "%s"', ddir, d.get("name"))
        doc_dir[did] = ddir
        pushed_before = engine.stats.get("pages pushed", 0)
        for page, parent in _walk_pages(pages):
            if page.get("deleted"):
                continue
            _sync_page(engine, d, ddir, page, parent, page_rel, can_pull, can_push)
        # remember what we saw, to skip this doc until something changes
        for r in page_rel.values():
            if r.startswith(ddir + "/") and r not in local_pages:
                local_pages.append(r)
        # a push of ours changed date_updated: leave it unset so the next pass re-reads the doc once
        updated = None if engine.stats.get("pages pushed", 0) != pushed_before else d.get("date_updated")
        engine.db.update("doc", did, path=ddir, extra={"updated": updated, "files": local_state(ddir)})

    # new local pages
    if push:
        dir_to_doc = {v: k for k, v in doc_dir.items()}
        for rel in sorted(local_pages):
            n = engine.index.note(rel)
            if n is None or n.get("clickup_page_id") or n.get("sync") is False:
                continue
            parts = Path(rel).parts
            i = parts.index(docs_dir)
            k = _doc_dir_len(parts, docs_dir, arch)
            if k is None:
                continue  # a loose file directly in Docs/
            ddir = Path(*parts[:k]).as_posix()
            did = dir_to_doc.get(ddir)
            if did is None and k == i + 3:
                log.warning("%s: new docs can't be created archived (ClickUp's API cannot archive docs); move it out of %s", rel, arch)
                continue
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
            rel_in_doc = Path(*parts[k:])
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
        while rel in engine.index.notes or name_taken((engine.root / rel).parent, Path(rel).name):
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
