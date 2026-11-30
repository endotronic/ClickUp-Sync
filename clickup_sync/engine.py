"""The reconciler: one full pass (or a targeted pass) over structure, tasks, attachments and docs."""

from __future__ import annotations

import collections
import datetime as dt
import logging
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .api.client import ClickUpClient, ClickUpError
from .config import Config, SpaceConfig
from .mapping import (
    MERGE_FIELDS,
    PULL_ONLY,
    P,
    Ctx,
    apply_to_note,
    date_to_ms,
    local_canon,
    local_tz,
    note_title,
    remote_canon,
    remote_checklists,
    remote_update_payload,
    PRIORITY_IDS,
)
from .merge import _flatten, merge
from .naming import rewrite_links, sanitize
from .notes.body import normalize_md, parse_body, render_body, Checklist
from .notes.note import DateStr, Note
from .state.db import StateDB
from .vault import VaultIndex, VaultWriter, name_taken

log = logging.getLogger("clickup_sync")

TASK_FIELDS = MERGE_FIELDS + ["list"]
# Bump when the on-disk representation changes: the next pass revisits every note once.
LAYOUT_VERSION = 3
BODY_CONFLICT_SENTINEL = "\0unresolved-conflict"


class DeletionHold(Exception):
    pass


@dataclass
class Container:
    kind: str  # space | folder | list
    cid: str
    name: str
    rel: str  # directory, relative to vault root
    space_id: str
    sc: SpaceConfig
    obj: dict = field(default_factory=dict)

    @property
    def archived(self) -> bool:
        return bool(self.obj.get("archived"))

    @property
    def can_pull(self) -> bool:
        return self.sc.mode in ("two_way", "pull_only")

    @property
    def can_push(self) -> bool:
        return self.sc.mode in ("two_way", "push_only")


@dataclass
class RemoteTree:
    spaces: dict[str, dict] = field(default_factory=dict)
    folders: dict[str, dict] = field(default_factory=dict)
    lists: dict[str, dict] = field(default_factory=dict)
    tasks: dict[str, dict] = field(default_factory=dict)
    complete: bool = True  # False when only a subset of tasks was fetched


class Engine:
    def __init__(self, cfg: Config, client: ClickUpClient, db: StateDB | None = None):
        self.cfg = cfg
        self.client = client
        self.root = Path(cfg.vault_path)
        self.db = db or StateDB(cfg.state_path)
        if cfg.dry_run:
            self.db.read_only = True  # a dry run must leave no trace, including in the state DB
        self.writer = VaultWriter(self.root, cfg.dry_run)
        self.team = str(cfg.workspace_id)
        self.ctx: Ctx | None = None
        self.index = VaultIndex(self.root)
        self.containers: dict[str, Container] = {}  # cid -> container (spaces, folders, lists)
        self.dir_to_list: dict[str, str] = {}  # list dir rel -> list id
        self.id_to_rel: dict[str, str] = {}  # task id -> note rel
        self.stats: collections.Counter = collections.Counter()
        self.lock = threading.Lock()
        self.deletion_hold = False
        self.confirm_deletions = False
        self.recent: collections.deque = collections.deque(maxlen=200)
        self.last_pass: float = 0.0
        self.last_error: str | None = None
        self._members_loaded = False
        self._current_dir: str | None = None
        self._tree: RemoteTree | None = None
        self._migrating = False
        self._person_by_id: dict[str, str] = {}
        self._person_stems: dict[str, str] = {}
        self._plan: list[tuple[int, str, Any]] = []  # (weight, description, action) deletions
        self._dir_by_id: dict[tuple[str, str], str] = {}
        self._touched: set[str] = set()  # other ends of relations changed in this pass

    # ------------------------------------------------------------------ util
    def act(self, msg: str, *args: Any) -> None:
        text = msg % args if args else msg
        prefix = "DRY-RUN would " if self.cfg.dry_run else ""
        log.info("%s%s", prefix, text)
        self.recent.append((time.time(), prefix + text))

    def _load_ctx(self) -> None:
        if self.ctx and self._members_loaded:
            return
        user_tz = None
        try:
            user_tz = self.client.user().get("timezone")
        except ClickUpError as e:
            log.warning("could not read user: %s", e)
        self.ctx = Ctx(cfg=self.cfg, tz=local_tz(self.cfg, user_tz))
        try:
            for m in self.client.members(self.team):
                mid = str(m["id"])
                name = m.get("username") or m.get("email") or mid
                self.ctx.members_by_id[mid] = name
                for k in (m.get("username"), m.get("email"), mid):
                    if k:
                        self.ctx.members_by_name[str(k).casefold()] = mid
        except ClickUpError as e:
            log.warning("could not list members: %s", e)
        self.ctx.id_for_stem = self._id_for_stem
        self.ctx.stem_for_id = self._stem_for_id
        if self.cfg.layout.assignee_links:
            self.ctx.person_link = self._person_link
            self.ctx.person_id = self._person_id
        self._members_loaded = True

    def _id_for_stem(self, stem: str) -> str | None:
        rels = self.index.by_stem.get(stem.casefold(), [])
        if len(rels) > 1 and self._current_dir is not None:
            # ambiguous name: like Obsidian, prefer the note in the same folder
            near = [r for r in rels if Path(r).parent.as_posix() == self._current_dir]
            rels = near if len(near) == 1 else rels
        if len(rels) != 1:
            return None
        rel = rels[0]
        for tid, r in self.id_to_rel.items():
            if r == rel:
                return tid
        n = self.index.note(rel)
        if n is not None and n.get("clickup_id"):
            return str(n.get("clickup_id"))
        return None

    def _stem_for_id(self, tid: str) -> str | None:
        rel = self.id_to_rel.get(tid)
        return Path(rel).stem if rel else None

    # ---------------------------------------------------------------- people
    def _load_people(self) -> None:
        """Person notes: top-level notes and notes in people_dir, matched by clickup_user_id or name."""
        self._person_by_id: dict[str, str] = {}
        self._person_stems: dict[str, str] = {}  # casefolded stem -> stem
        if not self.cfg.layout.assignee_links:
            return
        pdir = self.cfg.layout.people_dir
        for rel in self.index.notes:
            p = Path(rel)
            if p.parent.as_posix() not in (".", pdir):
                continue
            n = self.index.note(rel)
            if n is None:
                continue
            uid = n.get("clickup_user_id")
            if uid:
                self._person_by_id.setdefault(str(uid), p.stem)
            self._person_stems.setdefault(p.stem.casefold(), p.stem)

    def _person_id(self, name: str) -> str | None:
        key = name.casefold()
        for uid, stem in self._person_by_id.items():
            if stem.casefold() == key:
                return uid
        return self.ctx.members_by_name.get(key)

    def _person_link(self, username: str) -> str:
        mid = self.ctx.members_by_name.get(username.casefold())
        if not mid:
            return username  # not a workspace member: leave the plain name
        stem = self._person_by_id.get(mid)
        if stem is None:
            existing = self._person_stems.get(sanitize(username).casefold())
            if existing and self._person_id(existing) in (None, mid):
                stem = existing
                self._person_by_id[mid] = stem
        if stem is None:
            stem = sanitize(username)
            if self.index.stem_taken(stem):
                stem = f"{stem} (person)"
            rel = f"{self.cfg.layout.people_dir}/{stem}.md"
            note = Note.new(Path(rel))
            if self.cfg.layout.person_type:
                note.set("type", self.cfg.layout.person_type)
            if stem != username:
                note.set("aliases", [username])
            note.set("clickup_user_id", mid)
            self.writer.write_note(note, rel, "(person)")
            self.index.add(rel)
            self.index._cache[rel] = note
            self._person_by_id[mid] = stem
            self._person_stems[stem.casefold()] = stem
            self.act('create person note "%s"', rel)
        return f"[[{stem}]]"

    def _space_map(self, c: Container | None) -> dict | None:
        if c and c.sc.status_map is not None:
            return c.sc.status_map
        return None

    def _folder_note_rel(self, dir_rel: str) -> str:
        name = Path(dir_rel).name
        return f"{dir_rel}/{name}.md" if dir_rel else f"{name}.md"

    # ---------------------------------------------------------------- remote
    def fetch_tree(self) -> RemoteTree:
        tree = RemoteTree()
        arch = self.cfg.layout.include_archived
        spaces = self.client.spaces(self.team) + (self.client.spaces(self.team, archived=True) if arch else [])
        for sp in spaces:
            sc = self.cfg.space_for(sp["id"], sp["name"])
            if not sc or sp["id"] in tree.spaces:
                continue
            tree.spaces[sp["id"]] = sp
            folders = self.client.folders(sp["id"]) + (self.client.folders(sp["id"], archived=True) if arch else [])
            for f in folders:
                if f.get("hidden"):
                    continue  # its lists are the space's folderless lists
                tree.folders[f["id"]] = f
                lists = self.client.folder_lists(f["id"]) + (self.client.folder_lists(f["id"], archived=True) if arch else [])
                for l in lists:
                    tree.lists[l["id"]] = dict(l, _space_id=sp["id"], _folder_id=f["id"])
            lists = self.client.folderless_lists(sp["id"]) + (self.client.folderless_lists(sp["id"], archived=True) if arch else [])
            for l in lists:
                tree.lists[l["id"]] = dict(l, _space_id=sp["id"], _folder_id=None)
        for lid in tree.lists:
            for t in self.client.iter_list_tasks(lid):
                # a task can show up in several lists; its home list wins
                if t["id"] in tree.tasks and (t.get("list") or {}).get("id") != lid:
                    continue
                tree.tasks[t["id"]] = t
        if arch and tree.spaces:
            for t in self.client.iter_team_tasks(self.team, space_ids=list(tree.spaces), archived=True):
                if (t.get("list") or {}).get("id") in tree.lists:
                    tree.tasks[t["id"]] = t
        return tree

    # ------------------------------------------------------------------ pass
    def run_pass(self, pull: bool = True, push: bool = True, tree: RemoteTree | None = None, docs: bool | None = None) -> collections.Counter:
        """One reconciliation pass. docs defaults to True for a full pass (tree fetched here)."""
        with self.lock:
            t0 = time.time()
            self.stats = collections.Counter()
            self._load_ctx()
            self.index = VaultIndex.scan(self.root)
            self.id_to_rel = {}
            self.writer.mkdir("")
            self._migrating = self.db.kv_get("layout_version") != LAYOUT_VERSION
            self._load_people()
            if docs is None:
                docs = tree is None
            if tree is None:
                tree = self.fetch_tree()
            self._tree = tree
            self._plan = []
            log.info(
                "pass start: %d spaces, %d folders, %d lists, %d tasks remote; %d notes local",
                len(tree.spaces), len(tree.folders), len(tree.lists), len(tree.tasks), len(self.index.notes),
            )
            self._sync_structure(tree, pull, push)
            self._sync_tasks(tree, pull, push)
            if pull:
                from .listnote import sync_hierarchy_indexes, sync_list_notes

                sync_list_notes(self, tree)
            # empty archive folders serve no purpose
            if self.root.is_dir():
                for d in sorted(self.root.rglob(self.cfg.layout.archive_dir), reverse=True):
                    if d.is_dir() and not any(d.iterdir()):
                        self.writer.rmdir(d.relative_to(self.root).as_posix())
            if self.cfg.docs and docs:
                try:
                    from .docs import sync_docs

                    sync_docs(self, pull, push)
                except ClickUpError as e:
                    log.warning("docs sync skipped: %s", e)
            if pull:
                sync_hierarchy_indexes(self, tree)
            self.last_pass = time.time()
            self.db.kv_set("last_full_pass", int(self.last_pass * 1000))
            if self._migrating and not self.stats.get("errors"):
                self.db.kv_set("layout_version", LAYOUT_VERSION)
            summary = ", ".join(f"{k} {v}" for k, v in sorted(self.stats.items())) or "no changes"
            log.info("pass complete in %.1fs: %s", time.time() - t0, summary)
            return self.stats

    # ------------------------------------------------------------- structure
    def _build_dir_index(self) -> None:
        """(kind, id) -> directory, from folder notes anywhere in the vault (survives local moves)."""
        self._dir_by_id: dict[tuple[str, str], str] = {}
        for rel in self.index.notes:
            p = Path(rel)
            if p.stem != p.parent.name:
                continue
            n = self.index.note(rel)
            if n is None:
                continue
            for kind in ("space", "folder", "list"):
                v = n.get(f"clickup_{kind}_id")
                if v:
                    self._dir_by_id.setdefault((kind, str(v)), p.parent.as_posix())

    def _match_dir(self, kind: str, cid: str, parent_rel: str, name: str) -> str | None:
        id_key = f"clickup_{kind}_id"
        row = self.db.get(kind, cid)
        if row and row.path and (self.root / row.path).is_dir():
            fn = self._folder_note_rel(row.path)
            n = self.index.note(fn) if fn in self.index.notes else None
            if n is None or str(n.get(id_key) or "") in ("", cid):
                return row.path
        rel = self._dir_by_id.get((kind, cid))
        if rel:
            return rel
        parent = self.root / parent_rel
        if not parent.is_dir():
            return None
        want = sanitize(name).casefold()
        for d in sorted(p for p in parent.iterdir() if p.is_dir() and not p.name.startswith(".")):
            if d.name.casefold() != want:
                continue
            rel = (Path(parent_rel) / d.name).as_posix() if parent_rel else d.name
            fn = self._folder_note_rel(rel)
            n = self.index.note(fn) if fn in self.index.notes else None
            if n is not None and any(n.get(k) for k in ("clickup_space_id", "clickup_folder_id", "clickup_list_id")):
                continue
            if self.db.by_path(rel):
                continue
            return rel
        return None

    def _unique_dir(self, parent_rel: str, name: str) -> str:
        base = sanitize(name)
        cand = base
        n = 2
        while True:
            rel = f"{parent_rel}/{cand}" if parent_rel else cand
            # directories only need unique names among siblings (case-insensitively); task notes
            # stay vault-unique
            if not name_taken(self.root / parent_rel if parent_rel else self.root, cand):
                return rel
            cand = f"{base} ({n})"
            n += 1

    def _container_url(self, kind: str, cid: str) -> str:
        code = {"space": "s", "folder": "f", "list": "li"}[kind]
        return f"https://app.clickup.com/{self.team}/v/{code}/{cid}"

    def _ensure_folder_note(self, c: Container, description: str | None = None) -> None:
        if not self.cfg.layout.folder_notes:
            return
        rel = self._folder_note_rel(c.rel)
        type_value = getattr(self.cfg.layout, f"{c.kind}_type")
        id_key = f"clickup_{c.kind}_id"
        note = self.index.note(rel) if rel in self.index.notes else None
        created = note is None
        if note is None:
            if not c.can_pull and not (self.root / c.rel).exists():
                return
            note = Note.new(Path(rel))
        changed = created
        if type_value and "type" not in note:
            changed |= note.set("type", type_value)
        if c.name != Path(c.rel).name and c.name not in (note.get("aliases") or []):
            changed |= note.set("aliases", [c.name] + [a for a in (note.get("aliases") or []) if a])
        changed |= note.set(id_key, c.cid)
        changed |= note.set("clickup_url", self._container_url(c.kind, c.cid))
        if changed:
            self.writer.write_note(note, rel, f"({c.kind} note)")
            self.index.add(rel)
            self.index._cache[rel] = note
            if created:
                self.stats[f"{c.kind} notes created"] += 1

    def _sync_structure(self, tree: RemoteTree, pull: bool, push: bool) -> None:
        self.containers = {}
        self.dir_to_list = {}
        self._build_dir_index()
        for kind, items in (("space", tree.spaces), ("folder", tree.folders), ("list", tree.lists)):
            for cid, obj in items.items():
                if kind == "space":
                    parent = None
                    sc = self.cfg.space_for(cid, obj["name"])
                    assert sc
                    parent_rel, dir_name, space_id = "", sc.folder or obj["name"], cid
                else:
                    pid = obj["space"]["id"] if kind == "folder" else (obj["_folder_id"] or obj["_space_id"])
                    parent = self.containers.get(pid)
                    if parent is None:
                        continue
                    sc, parent_rel, dir_name, space_id = parent.sc, parent.rel, obj["name"], parent.space_id
                row = self.db.get(kind, cid)
                rel = self._match_dir(kind, cid, parent_rel, dir_name)
                c = Container(kind, cid, obj["name"], rel or "", space_id, sc, obj)
                if rel is None:
                    if row and row.path and not row.deleted:
                        # it was synced and its directory is gone: deleted in the vault
                        if self._plan_local_container_delete(c, tree, pull, push):
                            continue
                    if not (pull and c.can_pull):
                        continue
                    rel = self._unique_dir(self._arch_parent(parent_rel) if c.archived else parent_rel, dir_name)
                    c.rel = rel
                    self.writer.mkdir(rel)
                    self.act('create folder "%s" for %s "%s"', rel, kind, obj["name"])
                elif kind != "space" and self._logical_parent(rel) != parent_rel:
                    prev_parent = (row.extra or {}).get("parent") if row else None
                    if prev_parent and prev_parent != parent.cid and pull and c.can_pull:
                        new_rel = self._unique_dir(self._arch_parent(parent_rel) if self._in_archive_dir(rel) else parent_rel, dir_name)
                        self._move_dir(rel, new_rel)
                        self.act('move "%s" -> "%s" (%s moved in ClickUp)', rel, new_rel, kind)
                        rel = c.rel = new_rel
                    elif not prev_parent or prev_parent == parent.cid:
                        log.info('%s "%s" is at %s locally; ClickUp has it under "%s" (moving %ss via the API is not supported)', kind, obj["name"], rel, parent.name, kind)
                self.containers[cid] = c
                if kind == "list":
                    self.dir_to_list[rel] = cid
                extra = dict(row.extra) if row else {}
                extra.update(name=obj["name"], parent=parent.cid if parent else None)
                self.db.update(kind, cid, path=rel, deleted=False, extra=extra)
                self._ensure_folder_note(c)
                new_rel = self._sync_container_archived(c, pull, push)
                if new_rel != c.rel:
                    if kind == "list":
                        del self.dir_to_list[c.rel]
                        self.dir_to_list[new_rel] = cid
                    c.rel = new_rel
                    self.db.update(kind, cid, path=new_rel)
                if kind == "list":
                    self._sync_list_description(c, pull, push)
        self._plan_remote_container_deletes(tree, pull)
        if push:
            self._create_local_containers(tree)

    def _container_tasks(self, c: Container, tree: RemoteTree) -> int:
        lists = {c.cid} if c.kind == "list" else {
            lid for lid, l in tree.lists.items() if c.cid in (l["_space_id"], l["_folder_id"])
        }
        return sum(1 for t in tree.tasks.values() if (t.get("list") or {}).get("id") in lists)

    def _plan_local_container_delete(self, c: Container, tree: RemoteTree, pull: bool, push: bool) -> bool:
        """Directory of a synced container is gone. Returns True if it should not be recreated."""
        mode = self.cfg.deletions.vault_deleted
        if mode == "ignore" or (not push and c.can_push):
            return True  # never touch ClickUp from a pull-only run
        if not c.can_push:
            return False  # ClickUp is authoritative here: recreate the directory
        n = self._container_tasks(c, tree)
        if mode == "archive" and c.kind != "list":
            log.warning('%s "%s" was deleted locally, but ClickUp\'s API cannot archive %ss; leaving it in ClickUp', c.kind, c.name, c.kind)
            return True

        def run():
            if mode == "archive":
                self.client.request("PUT", f"list/{c.cid}", json={"archived": True})
                self.act('archive list "%s" (%s): its folder was deleted', c.name, c.cid)
            else:
                self.client.request("DELETE", f"{c.kind}/{c.cid}")
                self.act('delete %s "%s" (%s) and its %d tasks: its folder was deleted', c.kind, c.name, c.cid, n)
                if not self.cfg.dry_run:
                    self.db.update(c.kind, c.cid, deleted=True)
                    self._prune_tree(c)
            self.stats[f"{c.kind}s {'archived' if mode == 'archive' else 'deleted'}"] += 1

        # deleting a whole space always needs an explicit confirmation
        weight = n + 1 if c.kind != "space" else max(n + 1, self.cfg.deletions.max_per_pass + 1)
        self._plan.append((weight, f'{mode} {c.kind} "{c.name}"', run))
        return True

    def _prune_tree(self, c: Container) -> None:
        """Drop a container we just deleted in ClickUp (and everything in it) from the cached tree,
        so passes before the next full fetch don't see it as still there."""
        tree = self._tree
        if tree is None:
            return
        if c.kind == "space":
            lists = {l for l, o in tree.lists.items() if o["_space_id"] == c.cid}
            for f in [f for f, o in tree.folders.items() if o["space"]["id"] == c.cid]:
                tree.folders.pop(f, None)
            tree.spaces.pop(c.cid, None)
        elif c.kind == "folder":
            lists = {l for l, o in tree.lists.items() if o["_folder_id"] == c.cid}
            tree.folders.pop(c.cid, None)
        else:
            lists = {c.cid}
        for l in lists:
            tree.lists.pop(l, None)
        for t in [t for t, o in tree.tasks.items() if (o.get("list") or {}).get("id") in lists]:
            tree.tasks.pop(t, None)

    def _remote_container_gone(self, kind: str, cid: str) -> bool:
        try:
            obj = self.client.get(f"{kind}/{cid}")
        except ClickUpError as e:
            return e.status in (401, 403, 404)
        return bool(obj.get("deleted"))

    def _plan_remote_container_deletes(self, tree: RemoteTree, pull: bool) -> None:
        mode = self.cfg.deletions.clickup_deleted
        present = {"space": tree.spaces, "folder": tree.folders, "list": tree.lists}
        planned_dirs: list[str] = []
        for kind in ("space", "folder", "list"):
            for row in self.db.all(kind):
                if row.cid in present[kind] or not row.path:
                    continue
                if not (self.root / row.path).is_dir() or any(row.path == d or row.path.startswith(d + "/") for d in planned_dirs):
                    self.db.update(kind, row.cid, deleted=True)
                    continue
                if not self._remote_container_gone(kind, row.cid):
                    log.info('%s %s (%s) is no longer in scope; leaving its folder alone and no longer syncing it', kind, row.cid, row.path)
                    self.db.update(kind, row.cid, deleted=True)
                    continue
                if mode == "ignore" or not pull:
                    continue
                c = next((x for x in self.containers.values() if x.rel and (row.path == x.rel)), None)
                if c is not None and not c.can_pull:
                    continue
                planned_dirs.append(row.path)
                n = sum(1 for r in self.index.notes if r.startswith(row.path + "/"))

                def run(kind=kind, row=row):
                    self._delete_local_dir(row.path, f"{kind} was deleted in ClickUp")
                    self.stats[f"{kind} folders deleted"] += 1
                    if not self.cfg.dry_run:
                        self.db.update(kind, row.cid, deleted=True)

                self._plan.append((max(n, 1), f'delete folder "{row.path}"', run))

    def _delete_local_dir(self, rel: str, reason: str) -> None:
        """Remove what the sync owns under rel (synced notes, folder notes, attachments); keep anything else."""
        if self.cfg.deletions.clickup_deleted == "trash":
            dst = self.writer.trash(rel)
            self.act('move "%s" to "%s": %s', rel, dst, reason)
            return
        kept = []
        root = self.root / rel
        for p in sorted(root.rglob("*"), reverse=True):
            r = p.relative_to(self.root).as_posix()
            if p.is_dir():
                self.writer.rmdir(r)
                continue
            owned = f"/{self.cfg.layout.attachments_dir}/" in f"/{r}"
            if p.suffix == ".md":
                n = self.index.note(r) if r in self.index.notes else None
                owned = p.name == self.cfg.layout.list_index_file or (n is not None and (
                    any(str(k).startswith("clickup_") for k in n.fm) or p.stem == p.parent.name
                ))
            if owned:
                self.writer.delete(r)
                self.index.remove(r)
            else:
                kept.append(r)
        self.writer.rmdir(rel)
        self.act('delete "%s": %s%s', rel, reason, f" (kept {len(kept)} unsynced files)" if kept else "")
        if kept:
            log.warning("kept unsynced files under %s: %s", rel, kept[:10])

    # ----------------------------------------------------------- archive dirs
    def _in_archive_dir(self, rel: str) -> bool:
        return Path(rel).parent.name == self.cfg.layout.archive_dir

    def _logical_parent(self, rel: str) -> str:
        """Parent directory, skipping an archive folder."""
        p = Path(rel).parent
        if p.name == self.cfg.layout.archive_dir:
            p = p.parent
        s = p.as_posix()
        return "" if s == "." else s

    def _arch_parent(self, parent_rel: str) -> str:
        return f"{parent_rel}/{self.cfg.layout.archive_dir}" if parent_rel else self.cfg.layout.archive_dir

    def _move_dir(self, src: str, dst: str) -> None:
        self.writer.move(src, dst)
        if not self.cfg.dry_run:
            if Path(src).parent.name == self.cfg.layout.archive_dir:
                self.writer.rmdir(str(Path(src).parent))  # drop an archive folder left empty
            # paths below the moved directory changed
            self.index = VaultIndex.scan(self.root)
            self._build_dir_index()
            for c in self.containers.values():
                if c.rel == src or c.rel.startswith(src + "/"):
                    old = c.rel
                    c.rel = dst + c.rel[len(src):]
                    if c.kind == "list":
                        self.dir_to_list.pop(old, None)
                        self.dir_to_list[c.rel] = c.cid
                    self.db.update(c.kind, c.cid, path=c.rel)

    def _sync_container_archived(self, c: Container, pull: bool, push: bool) -> str:
        """Archived <-> the container's directory sits in its parent's archive folder.
        Lists sync both ways; ClickUp's API cannot archive spaces or folders, so those only follow
        ClickUp. Returns the container's (possibly new) directory."""
        rel = c.rel
        fn = self._folder_note_rel(rel)
        note = self.index.note(fn) if fn in self.index.notes else None
        legacy = note is not None and note.get("archived") is True
        local, remote = self._in_archive_dir(rel) or legacy, c.archived
        row = self.db.get(c.kind, c.cid)
        extra = dict(row.extra) if row else {}
        base = extra.get("archived") or {"l": remote, "r": remote}
        lchg, rchg = local != base["l"], remote != base["r"]
        final = local
        if local != remote:
            if (rchg or not lchg) and pull and c.can_pull:
                final = remote
                self.act('%s "%s" was %s in ClickUp', c.kind, c.name, "archived" if remote else "unarchived")
            elif lchg and push and c.can_push and c.kind == "list":
                try:
                    self.client.request("PUT", f"list/{c.cid}", json={"archived": local})
                    self.act('%s list "%s" in ClickUp', "archive" if local else "unarchive", c.name)
                    c.obj["archived"] = local
                except ClickUpError as e:
                    log.error('list "%s": could not change archived: %s', c.name, e)
            elif lchg and c.kind != "list":
                log.warning('%s "%s": ClickUp\'s API cannot archive %ss; change it in ClickUp', c.kind, c.name, c.kind)
        if legacy and note is not None:
            note.delete("archived")
            self.writer.write_note(note, fn, "(archived is now the folder location)")
        want_parent = self._arch_parent(self._logical_parent(rel)) if final else self._logical_parent(rel)
        cur_parent = Path(rel).parent.as_posix()
        if (cur_parent if cur_parent != "." else "") != want_parent:
            new_rel = self._unique_dir(want_parent, Path(rel).name)
            self._move_dir(rel, new_rel)
            self.act('move "%s" -> "%s"', rel, new_rel)
            rel = new_rel
        extra["archived"] = {"l": final, "r": bool(c.obj.get("archived"))}
        self.db.update(c.kind, c.cid, extra=extra)
        return rel

    def _sync_list_description(self, c: Container, pull: bool, push: bool) -> None:
        """List description <-> body of the list's folder note."""
        if not self.cfg.layout.folder_notes:
            return
        rel = self._folder_note_rel(c.rel)
        note = self.index.note(rel) if rel in self.index.notes else None
        if note is None:
            return
        remote = normalize_md(c.obj.get("content") or "")
        row = self.db.get("list", c.cid)
        base = (row.extra or {}).get("desc") if row else None
        from .listnote import is_generated

        if is_generated(note.body):
            # written by the layout that generated the task list into this note: the body
            # isn't a description, so take ClickUp's and start the history fresh
            note.body = remote + "\n" if remote else ""
            self.writer.write_note(note, rel, "(list description replaces generated body)")
            self.act('restore description of list "%s" from ClickUp (task list now in %s)', c.name, self.cfg.layout.list_index_file)
            base = {"l": normalize_md(note.body), "r": remote}
        local = normalize_md(note.body)
        if base is None:
            if local == remote or not local:
                base = {"l": local, "r": local}  # first sync: the side with content wins
            elif not remote:
                base = {"l": remote, "r": remote}
        lchg = base is None or local != base["l"]
        rchg = base is None or remote != base["r"]
        new_base = {"l": local, "r": remote}
        if base is None and local and remote and local != remote:
            log.warning("list %r: description differs on both sides with no history; keeping both as is", c.name)
        elif rchg and not lchg and pull and c.can_pull and local != remote:
            note.body = remote + "\n" if remote else ""
            self.writer.write_note(note, rel, "(list description)")
            self.act('update description of list "%s" from ClickUp', c.name)
            new_base = {"l": normalize_md(note.body), "r": remote}
        elif lchg and not rchg and push and c.can_push and local != remote:
            try:
                self.client.request("PUT", f"list/{c.cid}", json={"name": c.obj["name"], "markdown_content": local})
                self.act('update description of list "%s" in ClickUp', c.name)
                fresh = self.client.list(c.cid) if not self.cfg.dry_run else {"content": local}
                new_base = {"l": local, "r": normalize_md(fresh.get("content") or "")}
            except ClickUpError as e:
                log.error("list %s description push failed: %s", c.name, e)
                new_base = base or new_base
        elif lchg and rchg and local != remote and base is not None:
            log.warning("list %r: description changed on both sides; keeping local, not pushing", c.name)
            new_base = base
        row = self.db.get("list", c.cid)
        extra = dict(row.extra) if row else {}
        extra["desc"] = new_base
        self.db.update("list", c.cid, extra=extra)

    def _create_local_containers(self, tree: RemoteTree) -> None:
        """Directories created in the vault become folders/lists (and spaces, if allowed) in ClickUp."""
        # anything that is or was linked to ClickUp is not "new" (e.g. a list deleted in ClickUp
        # whose folder is about to be removed, or one that is out of scope)
        known_dirs = {c.rel for c in self.containers.values()} | set(self._dir_by_id.values())
        for kind in ("space", "folder", "list"):
            known_dirs |= {r.path for r in self.db.all(kind, include_deleted=True) if r.path}
        skip_names = {self.cfg.layout.attachments_dir, self.cfg.layout.docs_dir, self.cfg.layout.archive_dir, self.cfg.layout.people_dir}

        def has_notes(d: Path) -> bool:
            return any(p.suffix == ".md" for p in d.iterdir() if p.is_file())

        def subdirs(rel: str) -> list[str]:
            p = self.root / rel
            if not p.is_dir():
                return []
            dirs = [
                (f"{rel}/{d.name}" if rel else d.name)
                for d in p.iterdir()
                if d.is_dir() and not d.name.startswith(".") and d.name not in skip_names
            ]
            # new lists and folders are created in the order their notes were written
            return sorted(dirs, key=lambda r: (self._dir_written(r), r))

        def folder_note_type(rel: str) -> str | None:
            fn = self._folder_note_rel(rel)
            n = self.index.note(fn) if fn in self.index.notes else None
            return str(n.get("type")) if n is not None and n.get("type") else None

        def is_list_dir(rel: str) -> bool:
            t = folder_note_type(rel)
            if t == self.cfg.layout.list_type:
                return True
            if t == self.cfg.layout.folder_type:
                return False
            own = [p for p in (self.root / rel).iterdir() if p.is_file() and p.suffix == ".md" and p.stem != Path(rel).name and p.name != self.cfg.layout.list_index_file]
            return bool(own) or not any(has_notes(self.root / s) for s in subdirs(rel))

        for space in [c for c in list(self.containers.values()) if c.kind == "space"]:
            if not space.can_push:
                continue
            for d in subdirs(space.rel):
                if d in known_dirs or not any((self.root / d).rglob("*.md")):
                    continue
                if is_list_dir(d):
                    self._create_list(space, d)
                else:
                    folder = self._create_folder(space, d)
                    if folder is None:
                        continue
                    for ld in subdirs(d):
                        if ld not in known_dirs and any((self.root / ld).rglob("*.md")):
                            self._create_list(folder, ld)
            for folder in [c for c in list(self.containers.values()) if c.kind == "folder" and c.space_id == space.cid]:
                for ld in subdirs(folder.rel):
                    if ld not in known_dirs and ld not in {c.rel for c in self.containers.values()} and any((self.root / ld).rglob("*.md")):
                        self._create_list(folder, ld)
        if self.cfg.create_spaces:
            for d in subdirs(""):
                if d in known_dirs or not any((self.root / d).rglob("*.md")):
                    continue
                fn = self._folder_note_rel(d)
                n = self.index.note(fn) if fn in self.index.notes else None
                if n is not None and n.get("clickup_space_id"):
                    continue  # linked to a space that is not in scope
                if self.cfg.spaces != "all" and not self.cfg.space_for("", d):
                    continue
                self._create_space(d)

    def _title_for_dir(self, rel: str) -> str:
        fn = self._folder_note_rel(rel)
        n = self.index.note(fn) if fn in self.index.notes else None
        if n is not None:
            al = n.get("aliases")
            if isinstance(al, list) and al and sanitize(str(al[0])) == Path(rel).name:
                return str(al[0])
        return Path(rel).name

    def _create_space(self, rel: str) -> None:
        name = self._title_for_dir(rel)
        sp = self.client.request("POST", f"team/{self.team}/space", json={"name": name, "multiple_assignees": True, "features": {"due_dates": {"enabled": True, "start_date": True, "remap_due_dates": False, "remap_closed_due_date": False}, "tags": {"enabled": True}, "priorities": {"enabled": True}, "checklists": {"enabled": True}, "dependency_warning": {"enabled": True}}})
        self.act('create space "%s" -> %s', name, sp["id"])
        if self._tree is not None:
            self._tree.spaces[sp["id"]] = sp
        self.stats["spaces created"] += 1
        sc = self.cfg.space_for(sp["id"], name) or SpaceConfig(id=sp["id"], name=name)
        c = Container("space", sp["id"], name, rel, sp["id"], sc, sp)
        self.containers[sp["id"]] = c
        self._ensure_folder_note(c)
        self.db.update("space", sp["id"], path=rel)
        for d in sorted((self.root / rel).iterdir()):
            if d.is_dir() and not d.name.startswith(".") and any(d.rglob("*.md")):
                self._create_list(c, f"{rel}/{d.name}")

    def _create_folder(self, space: Container, rel: str) -> Container | None:
        name = self._title_for_dir(rel)
        try:
            f = self.client.request("POST", f"space/{space.cid}/folder", json={"name": name})
        except ClickUpError as e:
            log.error('cannot create folder "%s": %s', name, e)
            return None
        self.act('create folder "%s" in space "%s" -> %s', name, space.name, f["id"])
        if self._tree is not None:
            self._tree.folders[f["id"]] = dict(f, space={"id": space.cid}, name=f.get("name") or name)
        self.stats["folders created"] += 1
        c = Container("folder", f["id"], name, rel, space.cid, space.sc, f)
        self.containers[f["id"]] = c
        self._ensure_folder_note(c)
        self.db.update("folder", f["id"], path=rel)
        return c

    def _create_list(self, parent: Container, rel: str) -> None:
        name = self._title_for_dir(rel)
        fn = self._folder_note_rel(rel)
        n = self.index.note(fn) if fn in self.index.notes else None
        desc = normalize_md(n.body) if n is not None else ""
        path = f"folder/{parent.cid}/list" if parent.kind == "folder" else f"space/{parent.cid}/list"
        payload: dict[str, Any] = {"name": name}
        if desc:
            payload["markdown_content"] = desc
        try:
            l = self.client.request("POST", path, json=payload)
        except ClickUpError as e:
            log.error('cannot create list "%s": %s', name, e)
            return
        self.act('create list "%s" in %s "%s" -> %s', name, parent.kind, parent.name, l["id"])
        self.stats["lists created"] += 1
        l.setdefault("name", name)
        l.setdefault("content", desc)
        if self._tree is not None:
            self._tree.lists[l["id"]] = dict(l, _space_id=parent.space_id, _folder_id=parent.cid if parent.kind == "folder" else None)
        c = Container("list", l["id"], name, rel, parent.space_id, parent.sc, l)
        self.containers[l["id"]] = c
        self.dir_to_list[rel] = l["id"]
        self._ensure_folder_note(c)
        self.db.update("list", l["id"], path=rel, extra={"name": name, "desc": {"l": desc, "r": desc}})

    # ----------------------------------------------------------------- tasks
    def _task_note_rels(self, list_rel: str) -> list[str]:
        prefix = list_rel + "/"
        skip = (prefix + self.cfg.layout.attachments_dir + "/", prefix + self.cfg.layout.docs_dir + "/")
        fn = self._folder_note_rel(list_rel)
        index_rel = f"{list_rel}/{self.cfg.layout.list_index_file}"
        out = []
        for rel in self.index.notes:
            if not rel.startswith(prefix) or rel in (fn, index_rel) or rel.startswith(skip):
                continue
            n = self.index.note(rel)
            if n is None:
                continue
            if n.fm_error:
                log.warning("skipping %s: frontmatter does not parse (%s)", rel, n.fm_error.splitlines()[0])
                continue
            if n.get("sync") is False:
                continue
            t = n.get("type")
            if t and self.cfg.layout.task_type and str(t) != self.cfg.layout.task_type:
                continue
            out.append(rel)
        return out

    def _creation_key(self, rel: str) -> tuple:
        try:
            return ((self.root / rel).stat().st_mtime, rel)
        except OSError:
            return (float("inf"), rel)

    def _dir_written(self, rel: str) -> float:
        """When a directory's content was first written: its earliest note's mtime."""
        times = [p.stat().st_mtime for p in (self.root / rel).rglob("*.md") if p.is_file()]
        return min(times) if times else float("inf")

    def _unique_stem(self, name: str, list_name: str, tid: str, except_rel: str | None = None) -> str:
        s = sanitize(name)
        for cand in (s, f"{s} ({sanitize(list_name)})", f"{s} ({tid})"):
            if not self.index.stem_taken(cand, except_rel):
                return cand
        return f"{s} ({tid}) {int(time.time())}"

    def _list_of_rel(self, rel: str) -> str | None:
        p = Path(rel).parent
        while p.as_posix() not in ("", "."):
            lid = self.dir_to_list.get(p.as_posix())
            if lid:
                return lid
            p = p.parent
        return None

    def _sync_tasks(self, tree: RemoteTree, pull: bool, push: bool) -> None:
        remote = {tid: t for tid, t in tree.tasks.items() if (t.get("list") or {}).get("id") in self.containers}
        self._touched = set()
        # --- local candidates
        local_by_id: dict[str, str] = {}
        unlinked: list[str] = []
        for lid, rel in [(c.cid, c.rel) for c in self.containers.values() if c.kind == "list"]:
            for nrel in self._task_note_rels(rel):
                n = self.index.note(nrel)
                cid = str(n.get("clickup_id") or "").strip()
                if cid:
                    if cid in local_by_id:
                        log.warning("%s and %s both claim clickup_id %s; treating %s as a new task", local_by_id[cid], nrel, cid, nrel)
                        unlinked.append(nrel)
                        continue
                    local_by_id[cid] = nrel
                else:
                    unlinked.append(nrel)
        # --- match remote -> local
        matched: dict[str, str] = {}
        self._remote = remote
        new_remote: list[str] = []
        locally_deleted: list[str] = []
        unlinked_set = set(unlinked)
        for tid, t in remote.items():
            rel = local_by_id.pop(tid, None)
            if rel is None:
                row = self.db.get("task", tid)
                if row and row.path and row.path in unlinked_set:
                    # the note lost its clickup_id property but is where we left it
                    rel = row.path
                    unlinked_set.discard(rel)
                elif row and row.base and not row.deleted:
                    locally_deleted.append(tid)
                    continue
                else:
                    lst = self.containers[t["list"]["id"]]
                    want = t["name"].strip().casefold()
                    for u in sorted(unlinked_set):
                        if self._list_of_rel(u) == lst.cid and note_title(self.index.note(u)).casefold() == want:
                            rel = u
                            unlinked_set.discard(u)
                            log.info('link "%s" to task %s (matched by title)', u, tid)
                            break
            if rel is None:
                new_remote.append(tid)
            else:
                matched[tid] = rel
        orphans = local_by_id  # notes with a clickup_id that isn't in the remote snapshot
        remote_deleted, moved_out = self._classify_orphans(orphans, remote, matched)
        for tid, rel in matched.items():
            self.id_to_rel[tid] = rel
        for tid, rel in orphans.items():
            self.id_to_rel.setdefault(tid, rel)

        # --- deletions (planned together with structure deletions, behind the safety valve)
        for tid in locally_deleted:
            lst = self.containers[remote[tid]["list"]["id"]]
            mode = self.cfg.deletions.vault_deleted
            if not lst.can_push:
                new_remote.append(tid)  # ClickUp is authoritative here: recreate the note
            elif mode != "ignore" and push:
                self._plan.append((1, f'{mode} task "{remote[tid]["name"]}"', lambda tid=tid: self._handle_local_delete(tid, remote[tid])))
        if self.cfg.deletions.clickup_deleted != "ignore" and pull:
            for tid in remote_deleted:
                lid = self._list_of_rel(orphans[tid])
                c = self.containers.get(lid) if lid else None
                if c is not None and not c.can_pull:
                    continue
                self._plan.append((1, f'delete note "{orphans[tid]}"', lambda tid=tid: self._handle_remote_delete(tid, orphans[tid])))
        self._execute_plan()
        for tid in moved_out:
            rel = orphans[tid]
            log.warning("%s: task %s moved out of the synced lists; no longer syncing it", rel, tid)
            self.db.update("task", tid, deleted=True, extra={"out_of_scope": True})

        # --- reserve paths for new remote tasks (so wikilinks resolve during this pass)
        planned: dict[str, str] = {}
        if pull:
            for tid in new_remote:
                t = remote[tid]
                lst = self.containers[t["list"]["id"]]
                if not lst.can_pull:
                    continue
                if not self.cfg.layout.include_closed and (t.get("status") or {}).get("type") in ("closed", "done"):
                    continue
                stem = self._unique_stem(t["name"], lst.name, tid)
                rel = f"{self._arch_parent(lst.rel) if t.get('archived') else lst.rel}/{stem}.md"
                self.index.add(rel)
                planned[tid] = rel
                self.id_to_rel[tid] = rel

        # --- create remote tasks for new local notes (parents first)
        if push:
            # in the order the notes were written: ClickUp shows new tasks in creation order
            self._create_remote_tasks(sorted(unlinked_set, key=self._creation_key), remote)

        # --- new notes from ClickUp
        for tid, rel in planned.items():
            self._create_note(remote[tid], rel)

        # --- merge everything that's linked
        for tid, rel in sorted(matched.items(), key=lambda kv: kv[1]):
            try:
                self._merge_task(tid, rel, remote[tid], pull, push)
            except ClickUpError as e:
                log.error("%s: ClickUp error: %s", rel, e)
                self.stats["errors"] += 1
            except Exception:
                log.exception("%s: failed to sync", rel)
                self.stats["errors"] += 1
        # tasks on the other end of a dependency/link we just changed: pull the reverse edge now
        done: set[str] = set()
        while self._touched - done:
            tid = sorted(self._touched - done)[0]
            done.add(tid)
            rel = self.id_to_rel.get(tid)
            if not rel or rel not in self.index.notes or self.cfg.dry_run:
                continue
            try:
                fresh = self.client.task(tid)
                if (fresh.get("list") or {}).get("id") in self.containers:
                    remote[tid] = fresh
                    self._merge_task(tid, rel, fresh, pull, push)
            except ClickUpError as e:
                log.warning("%s: could not refresh: %s", rel, e)

    def _classify_orphans(self, orphans: dict[str, str], remote: dict, matched: dict) -> tuple[list[str], list[str]]:
        deleted, moved_out = [], []
        for tid, rel in list(orphans.items()):
            row = self.db.get("task", tid)
            if row and (row.extra or {}).get("out_of_scope"):
                continue
            try:
                t = self.client.task(tid)
            except ClickUpError as e:
                if e.status in (401, 403, 404) or (isinstance(e.body, dict) and e.body.get("ECODE") in ("ITEM_013", "ITEM_015")):
                    if row and row.base:
                        deleted.append(tid)
                    else:
                        log.warning("%s: clickup_id %s no longer exists; it will be created as a new task", rel, tid)
                        n = self.index.note(rel)
                        if n is not None and not self.cfg.dry_run:
                            n.delete("clickup_id")
                            n.delete("clickup_url")
                            self.writer.write_note(n, rel, "(unlink)")
                    continue
                raise
            if (t.get("list") or {}).get("id") in self.containers and (self.cfg.layout.include_archived or not t.get("archived")):
                # visible after all (archived, or a paging race)
                remote[tid] = t
                if self._tree is not None:
                    self._tree.tasks[tid] = t
                matched[tid] = orphans.pop(tid)
            elif t.get("archived"):
                deleted.append(tid)  # archived tasks are not synced (include_archived: false)
            else:
                moved_out.append(tid)
        return deleted, moved_out

    def _execute_plan(self) -> None:
        plan, self._plan = self._plan, []
        if not plan:
            self.deletion_hold = False
            return
        total = sum(w for w, _, _ in plan)
        if total > self.cfg.deletions.max_per_pass and not self.confirm_deletions:
            log.error(
                "deletion hold: this pass would delete %d items (max_per_pass=%d): %s. Nothing was deleted. "
                "Confirm with POST /admin/confirm-deletions (service) or --confirm-deletions (CLI).",
                total, self.cfg.deletions.max_per_pass, "; ".join(d for _, d, _ in plan[:10]),
            )
            self.deletion_hold = True
            return
        self.deletion_hold = False
        self.confirm_deletions = False
        for _, desc, fn in plan:
            try:
                fn()
            except ClickUpError as e:
                log.error("%s failed: %s", desc, e)
                self.stats["errors"] += 1
        self.index = VaultIndex.scan(self.root)

    def _handle_local_delete(self, tid: str, task: dict) -> None:
        mode = self.cfg.deletions.vault_deleted
        row = self.db.get("task", tid)
        lst = self.containers.get(task["list"]["id"])
        if mode == "ignore" or (lst and not lst.can_push):
            return
        if mode == "archive":
            self.client.request("PUT", f"task/{tid}", json={"archived": True})
            self.act('archive task "%s" (%s): note %s was deleted', task["name"], tid, row.path if row else "?")
        else:
            self.client.request("DELETE", f"task/{tid}")
            self.act('delete task "%s" (%s): note was deleted', task["name"], tid)
        self.stats["tasks archived" if mode == "archive" else "tasks deleted"] += 1
        if self._tree is not None and mode == "delete":
            self._tree.tasks.pop(tid, None)
        if not self.cfg.dry_run:
            self.db.update("task", tid, deleted=True)

    def _handle_remote_delete(self, tid: str, rel: str) -> None:
        mode = self.cfg.deletions.clickup_deleted
        if mode == "ignore":
            return
        lid = self._list_of_rel(rel)
        c = self.containers.get(lid) if lid else None
        if c and not c.can_pull:
            return
        if mode == "trash":
            dst = self.writer.trash(rel)
            self.act("move %s to %s: task %s was deleted in ClickUp", rel, dst, tid)
        else:
            self.writer.delete(rel)
            att = self._att_dir(rel)
            if (self.root / att).is_dir():
                for p in sorted((self.root / att).rglob("*"), reverse=True):
                    r = p.relative_to(self.root).as_posix()
                    self.writer.rmdir(r) if p.is_dir() else self.writer.delete(r)
                self.writer.rmdir(att)
                self.writer.rmdir(str(Path(att).parent))
            self.act("delete %s: task %s was deleted in ClickUp", rel, tid)
        self.index.remove(rel)
        self.id_to_rel.pop(tid, None)
        if self._tree is not None:
            self._tree.tasks.pop(tid, None)
        self.stats["notes trashed" if mode == "trash" else "notes deleted"] += 1
        if not self.cfg.dry_run:
            self.db.update("task", tid, deleted=True, path=None)

    # ------------------------------------------------------------ create note
    def _create_note(self, t: dict, rel: str) -> None:
        ctx = self.ctx
        lst = self.containers[t["list"]["id"]]
        smap = self._space_map(lst)
        rc = remote_canon(t, ctx)
        note = Note.new(Path(rel))
        if self.cfg.layout.task_type:
            note.set("type", self.cfg.layout.task_type)
        stem = Path(rel).stem
        if stem != t["name"].strip():
            note.set("aliases", [t["name"].strip()])
        props = {f: rc[f] for f in ("status", "priority", "assignees", "tags", "start", "due", "completed", "parent", "blocked_by", "blocking", "links", "archived")}
        apply_to_note(note, props, ctx, space_status_map=smap)
        if t.get("date_created"):
            note.set(P["created"], DateStr(dt.datetime.fromtimestamp(int(t["date_created"]) / 1000, ctx.tz).strftime("%Y-%m-%d")))
        note.set("clickup_id", t["id"])
        note.set("clickup_url", t.get("url") or f"https://app.clickup.com/t/{t['id']}")
        note.body = render_body(rc["description"], [Checklist.from_dict(c) for c in rc["checklists"]])
        h = self.writer.write_note(note, rel, "(new task)")
        self.index._cache[rel] = note
        self.act('create note "%s" from task %s', rel, t["id"])
        self.stats["notes created"] += 1
        lc = self._local_canon(note, rel, rc)
        base = {f: {"l": lc.get(f), "r": rc.get(f)} for f in TASK_FIELDS if f != "list"}
        base["list"] = {"l": lst.cid, "r": lst.cid}
        att = self._sync_attachments(t, note, rel, pull=True, push=False)
        if att:
            h = self.writer.write_note(note, rel, "(attachments)")
        if not self.cfg.dry_run:
            prev = self.db.get("task", t["id"])
            self.db.put("task", t["id"], path=rel, base=base, file_hash=h, remote_updated=int(t.get("date_updated") or 0), extra=self._task_extra(t, prev.extra if prev else None))

    def _task_extra(self, t: dict, prev: dict | None = None) -> dict:
        extra = dict(prev or {})
        extra.pop("out_of_scope", None)
        if "attachments" in t:
            extra["attachments"] = {a["id"]: {"title": a.get("title"), "size": a.get("size")} for a in t.get("attachments") or []}
        return extra

    def _local_canon(self, note: Note, rel: str, remote_c: dict | None = None) -> dict:
        lid = self._list_of_rel(rel)
        c = self.containers.get(lid) if lid else None
        names = {cl["name"] for cl in (remote_c or {}).get("checklists", [])}
        self._current_dir = Path(rel).parent.as_posix()
        try:
            lc = local_canon(note, self.ctx, names, self._space_map(c))
        finally:
            self._current_dir = None
        lc["archived"] = self._in_archive_dir(rel) or lc["archived"]  # location; property is legacy
        lc["list"] = lid
        return lc

    # ---------------------------------------------------------- create remote
    def _create_remote_tasks(self, rels: list[str], remote: dict[str, dict]) -> None:
        pending = list(rels)
        for _ in range(10):
            if not pending:
                return
            progressed = False
            later = []
            for rel in pending:
                lid = self._list_of_rel(rel)
                c = self.containers.get(lid) if lid else None
                if c is None or not c.can_push:
                    continue
                note = self.index.note(rel)
                pv = note.get(P["parent"])
                if pv:
                    from .naming import parse_link

                    pl = parse_link(pv)
                    self._current_dir = Path(rel).parent.as_posix()
                    unresolved = pl and pl[0] == "name" and self._id_for_stem(pl[1]) is None
                    self._current_dir = None
                    if unresolved and pl[1].casefold() in self.index.by_stem:
                        later.append(rel)  # parent is a new local note too; create it first
                        continue
                try:
                    self._create_remote_task(rel, note, c, remote)
                    progressed = True
                except ClickUpError as e:
                    log.error("%s: could not create task: %s", rel, e)
                    self.stats["errors"] += 1
            pending = later
            if not progressed:
                break
        for rel in pending:
            log.warning("%s: parent could not be resolved; created without parent", rel)
            lid = self._list_of_rel(rel)
            note = self.index.note(rel)
            note.fm.pop(P["parent"], None)
            self._create_remote_task(rel, note, self.containers[lid], remote)

    def _create_remote_task(self, rel: str, note: Note, c: Container, remote: dict[str, dict]) -> None:
        ctx = self.ctx
        lc = self._local_canon(note, rel)
        payload: dict[str, Any] = {"name": lc["name"]}
        sent = {"name"}
        if lc["description"]:
            payload["markdown_content"] = lc["description"]
            sent.add("description")
        if lc["status"]:
            payload["status"] = lc["status"]
            sent.add("status")
        if lc["priority"]:
            payload["priority"] = PRIORITY_IDS[lc["priority"]]
            sent.add("priority")
        for f, key in (("start", "start_date"), ("due", "due_date")):
            if lc[f]:
                ms, has_time = date_to_ms(lc[f], ctx.tz)
                payload[key] = ms
                payload[f"{key}_time"] = has_time
                sent.add(f)
        if lc["tags"]:
            payload["tags"] = lc["tags"]
            sent.add("tags")
        ids = [ctx.members_by_name.get(a.casefold()) for a in lc["assignees"]]
        if lc["assignees"]:
            payload["assignees"] = [int(i) for i in ids if i]
            sent.add("assignees")
        if lc["parent"]:
            payload["parent"] = lc["parent"]
            sent.add("parent")
        try:
            t = self.client.request("POST", f"list/{c.cid}/task", json=payload)
        except ClickUpError as e:
            if "status" in payload and "status" in str(e.body).lower():
                log.warning('%s: status "%s" does not exist in list "%s"; creating with the default status', rel, payload["status"], c.name)
                payload.pop("status")
                sent.discard("status")
                t = self.client.request("POST", f"list/{c.cid}/task", json=payload)
            else:
                raise
        tid = t["id"]
        self.act('create task "%s" in list "%s" -> %s', lc["name"], c.name, tid)
        self.stats["tasks created"] += 1
        self.id_to_rel[tid] = rel
        note.set("clickup_id", tid)
        note.set("clickup_url", t.get("url") or f"https://app.clickup.com/t/{tid}")
        h = self.writer.write_note(note, rel, "(link new task)")
        if self.cfg.dry_run:
            return
        fresh = self.client.task(tid)
        rc = remote_canon(fresh, ctx)
        lc = self._local_canon(note, rel, rc)
        if lc["status"] is None:
            lc["status"] = rc["status"]
        base = {}
        for f in TASK_FIELDS:
            if f == "list":
                base[f] = {"l": c.cid, "r": c.cid}
            elif f in sent:
                base[f] = {"l": lc.get(f), "r": rc.get(f)}
            else:
                base[f] = {"l": rc.get(f), "r": rc.get(f)}
        self.db.put("task", tid, path=rel, base=base, file_hash=None, remote_updated=int(fresh.get("date_updated") or 0), extra=self._task_extra(fresh))
        remote[tid] = fresh
        if self._tree is not None:
            self._tree.tasks[tid] = fresh
        # the rest (checklists, relations, attachments) goes through a normal merge
        self._merge_task(tid, rel, fresh, pull=True, push=True)

    # ------------------------------------------------------------------ merge
    def _merge_task(self, tid: str, rel: str, t: dict, pull: bool, push: bool) -> None:
        ctx = self.ctx
        note = self.index.note(rel)
        if note is None:
            return
        row = self.db.get("task", tid)
        r_updated = int(t.get("date_updated") or 0)
        lst = self.containers[t["list"]["id"]]
        smap = self._space_map(lst)
        rc = remote_canon(t, ctx)
        rc["list"] = lst.cid
        if (
            row
            and row.base
            and not row.deleted
            and row.path == rel
            and row.file_hash == note.raw_hash
            and not self._migrating
            and all(rc.get(f) == row.base.get(f, {}).get("r") for f in TASK_FIELDS)
            and ("attachments" not in t or set((row.extra or {}).get("attachments", {})) == {a["id"] for a in t.get("attachments") or []})
        ):
            # Nothing changed on either side. (date_updated alone isn't trusted: ClickUp doesn't
            # bump it on the other task when a dependency or link is added.)
            return
        lc = self._local_canon(note, rel, rc)
        if lc["status"] is None:
            lc["status"] = rc["status"]  # no status property: no opinion (ClickUp always has one)
        base = row.base if row and not row.deleted else None
        try:
            mtime_ms = int((self.root / rel).stat().st_mtime * 1000)
        except OSError:
            mtime_ms = 0
        if self.cfg.conflicts_simple == "vault_wins":
            newer = "local"
        elif self.cfg.conflicts_simple == "clickup_wins":
            newer = "remote"
        else:
            newer = "remote" if r_updated >= mtime_ms else "local"
        local_c = Container("list", lc["list"], "", "", lst.space_id, lst.sc) if lc["list"] else lst
        res = merge(
            base,
            lc,
            rc,
            newer=newer,
            fields=TASK_FIELDS,
            can_push=push and lst.can_push and local_c.can_push,
            can_pull=pull and lst.can_pull,
            hold_description=bool(note.get("sync_conflict")),
        )
        if lc["list"] is None:
            res.push.pop("list", None)
        failed: set[str] = set()
        fresh = t
        if res.push:
            failed = self._push_task(tid, t, rc, res.push, smap, rel)
            if not self.cfg.dry_run:
                fresh = self.client.task(tid)
                if self._tree is not None:
                    self._tree.tasks[tid] = fresh
        # ---- pull
        pull_changes = dict(res.pull)
        for f in PULL_ONLY:
            if rc.get(f) != lc.get(f) and (pull and lst.can_pull):
                pull_changes[f] = rc.get(f)
        changed = False
        if pull_changes:
            changed |= apply_to_note(note, pull_changes, ctx, space_status_map=smap)
            if "name" in pull_changes:
                rel = self._rename_note(tid, rel, note, pull_changes["name"], lst.name)
            if "list" in pull_changes:
                rel = self._move_note(tid, rel, note, pull_changes["list"])
        # assignees written as plain names (older layout, or typed by hand) become person links
        if self.cfg.layout.assignee_links and "assignees" not in pull_changes:
            raw = note.get(P["assignees"])
            if isinstance(raw, list) and raw:
                from .naming import parse_link as _pl

                new_raw = []
                for v in raw:
                    pl = _pl(v)
                    name = pl[1] if pl and pl[0] == "name" else str(v)
                    mid = self._person_id(name)
                    new_raw.append(v if (pl and pl[0] == "name") or not mid else self._person_link(self.ctx.members_by_id.get(mid, name)))
                if new_raw != raw:
                    changed |= note.set(P["assignees"], new_raw)
        want_arch = res.merged.get("archived")
        if want_arch is not None and (pull and lst.can_pull or want_arch == lc["archived"]):
            if note.delete(P["archived"]):
                changed = True
            if self._in_archive_dir(rel) != bool(want_arch):
                rel = self._relocate_note(tid, rel, note, archived=bool(want_arch))
        for cf in res.conflicts:
            if cf.field == "description":
                stamp = dt.datetime.fromtimestamp(r_updated / 1000, ctx.tz).strftime("%Y-%m-%d %H:%M")
                quoted = "\n".join("> " + l if l else ">" for l in (cf.remote or "").split("\n"))
                block = f"> [!warning] Sync conflict: description changed in ClickUp\n> ClickUp version ({stamp}):\n{quoted}"
                note.body = note.body.rstrip("\n") + "\n\n" + block + "\n"
                note.set("sync_conflict", True)
                changed = True
                self.act('%s: description changed on both sides; kept the vault version and added the ClickUp version as a callout', rel)
            else:
                kept, other = (cf.local, cf.remote) if cf.kept == "local" else (cf.remote, cf.local)
                side = "vault" if cf.kept == "local" else "ClickUp"
                block = f"> [!warning] Sync conflict: {cf.field}\n> Kept the {side} value {kept!r}; the other side had {other!r}."
                note.body = note.body.rstrip("\n") + "\n\n" + block + "\n"
                changed = True
                self.act("%s: %s changed on both sides; kept the %s value", rel, cf.field, side)
            self.stats["conflicts"] += 1
        if note.get("sync_conflict") and not parse_body(note.body, set()).conflicts and not res.body_conflict:
            pass  # the user is still resolving; leave the flag to them
        changed |= note.set("clickup_id", tid) if str(note.get("clickup_id") or "") != tid else False
        if not note.get("clickup_url"):
            changed |= note.set("clickup_url", t.get("url") or f"https://app.clickup.com/t/{tid}")
        changed |= self._sync_attachments(fresh, note, rel, pull=pull and lst.can_pull, push=push and lst.can_push)
        if changed:
            note_hash = self.writer.write_note(note, rel, "(pull)")
            if res.pull or pull_changes:
                self.act('update note "%s" from ClickUp: %s', rel, ", ".join(sorted(pull_changes)))
                self.stats["notes updated"] += 1
        else:
            note_hash = note.raw_hash
        if self.cfg.dry_run:
            return
        # ---- new base
        rc2 = remote_canon(fresh, ctx)
        rc2["list"] = (fresh.get("list") or {}).get("id")
        lc2 = self._local_canon(note, rel, rc2)
        if lc2["status"] is None:
            lc2["status"] = rc2["status"]
        new_base = {f: {"l": lc2.get(f), "r": rc2.get(f)} for f in TASK_FIELDS}
        for f in failed:
            if base and f in base:
                new_base[f] = base[f]
            else:
                new_base[f] = {"l": None, "r": rc2.get(f)}
        if res.body_conflict is not None or note.get("sync_conflict"):
            new_base["description"] = {"l": BODY_CONFLICT_SENTINEL, "r": rc2.get("description")}
        prev = self.db.get("task", tid)
        self.db.put(
            "task", tid, path=rel, base=new_base, file_hash=note_hash,
            remote_updated=int(fresh.get("date_updated") or 0), extra=self._task_extra(fresh, prev.extra if prev else None),
        )

    # ------------------------------------------------------------------ push
    def _push_task(self, tid: str, t: dict, rc: dict, changes: dict, smap: dict | None, rel: str) -> set[str]:
        ctx = self.ctx
        failed: set[str] = set()

        def attempt(fields: Iterable[str], fn, *a, **kw):
            try:
                return fn(*a, **kw)
            except ClickUpError as e:
                if 400 <= e.status < 500 and e.status != 429:
                    # ClickUp rejected the value (e.g. a status the list doesn't have). Retrying
                    # won't help; accept the divergence until one side changes again.
                    log.warning("%s: ClickUp rejected %s: %s", rel, ",".join(fields), e.body)
                    self.stats["rejected"] += 1
                else:
                    log.error("%s: pushing %s failed: %s", rel, ",".join(fields), e)
                    failed.update(fields)
                    self.stats["errors"] += 1
                return None

        simple = {k: v for k, v in changes.items() if k in ("name", "status", "priority", "start", "due", "description", "archived")}
        if simple:
            payload = remote_update_payload(simple, ctx, smap)
            if "status" in changes and not changes["status"]:
                failed.add("status")
            attempt(simple.keys(), self.client.request, "PUT", f"task/{tid}", json=payload)
        if "parent" in changes:
            if changes["parent"]:
                attempt(["parent"], self.client.request, "PUT", f"task/{tid}", json={"parent": changes["parent"]})
            else:
                log.warning("%s: ClickUp's API cannot turn a subtask back into a task; parent left as is", rel)
                failed.add("parent")
        if "assignees" in changes:
            want = set(changes["assignees"])
            have = set(rc["assignees"])
            add = [ctx.members_by_name.get(a.casefold()) for a in want - have]
            rem = [ctx.members_by_name.get(a.casefold()) for a in have - want]
            unknown = [a for a in want - have if not ctx.members_by_name.get(a.casefold())]
            if unknown:
                log.warning("%s: unknown assignees %s (not workspace members)", rel, unknown)
            add_ids = [int(i) for i in add if i]
            rem_ids = [int(i) for i in rem if i]
            if add_ids or rem_ids:
                attempt(["assignees"], self.client.request, "PUT", f"task/{tid}", json={"assignees": {"add": add_ids, "rem": rem_ids}})
        if "tags" in changes:
            want, have = set(changes["tags"]), set(rc["tags"])
            for tag in sorted(want - have):
                attempt(["tags"], self.client.request, "POST", f"task/{tid}/tag/{urllib.parse.quote(tag, safe='')}")
            for tag in sorted(have - want):
                attempt(["tags"], self.client.request, "DELETE", f"task/{tid}/tag/{urllib.parse.quote(tag, safe='')}")
        for f, key in (("blocked_by", "depends_on"), ("blocking", "dependency_of")):
            if f not in changes:
                continue
            want, have = set(changes[f]), set(rc[f])
            for other in sorted(want - have):
                attempt([f], self.client.request, "POST", f"task/{tid}/dependency", json={key: other})
            for other in sorted(have - want):
                attempt([f], self.client.request, "DELETE", f"task/{tid}/dependency", params={key: other})
            self._touched |= want ^ have
        if "links" in changes:
            want, have = set(changes["links"]), set(rc["links"])
            for other in sorted(want - have):
                attempt(["links"], self.client.request, "POST", f"task/{tid}/link/{other}")
            for other in sorted(have - want):
                attempt(["links"], self.client.request, "DELETE", f"task/{tid}/link/{other}")
            self._touched |= want ^ have
        if "checklists" in changes:
            try:
                self._push_checklists(tid, t, changes["checklists"])
            except ClickUpError as e:
                log.error("%s: pushing checklists failed: %s", rel, e)
                failed.add("checklists")
                self.stats["errors"] += 1
        if "list" in changes and changes["list"]:
            attempt(["list"], self.client.request, "PUT", f"workspaces/{self.team}/tasks/{tid}/home_list/{changes['list']}", version=3)
        pushed = sorted(set(changes) - failed)
        if pushed:
            self.act('update task "%s" (%s) in ClickUp: %s', rc["name"], tid, ", ".join(pushed))
            self.stats["tasks updated"] += 1
        return failed

    def _push_checklists(self, tid: str, t: dict, target: list[dict]) -> None:
        _, ids = remote_checklists(t)
        have = _flatten(remote_checklists(t)[0])
        want = _flatten(target)
        cl_ids = dict(ids["cl"])
        item_ids = dict(ids["items"])

        def key_str(k: tuple) -> str:
            return "\x1f".join(k)

        # deletions first (deepest first), then checklists
        for k in sorted(set(have) - set(want), key=len, reverse=True):
            if len(k) == 1:
                cid = cl_ids.get(k[0])
                if cid:
                    self.client.request("DELETE", f"checklist/{cid}")
            else:
                if k[:1] not in want:
                    continue  # the whole checklist goes
                if len(k) > 2 and k[:-1] not in want:
                    continue  # its parent item is deleted too
                iid = item_ids.get(key_str(k))
                if iid:
                    self.client.request("DELETE", f"checklist/{cl_ids[k[0]]}/checklist_item/{iid}")
        for k in sorted(want, key=lambda k: want[k]["order"]):
            if len(k) == 1:
                if k not in have:
                    r = self.client.request("POST", f"task/{tid}/checklist", json={"name": k[0]}, fake={"checklist": {"id": f"dry-{k[0]}"}})
                    cl_ids[k[0]] = r["checklist"]["id"]
                continue
            cid = cl_ids[k[0]]
            if k not in have:
                r = self.client.request("POST", f"checklist/{cid}/checklist_item", json={"name": k[-1]}, fake={"checklist": {"items": []}})
                new_id = None
                for it in (r.get("checklist") or {}).get("items") or []:
                    if it["name"] == k[-1] and it["id"] not in item_ids.values():
                        new_id = it["id"]
                if new_id is None:
                    continue
                item_ids[key_str(k)] = new_id
                upd: dict[str, Any] = {}
                if want[k]["resolved"]:
                    upd["resolved"] = True
                if len(k) > 2:
                    upd["parent"] = item_ids.get(key_str(k[:-1]))
                if upd:
                    for attempt in range(4):
                        try:
                            self.client.request("PUT", f"checklist/{cid}/checklist_item/{new_id}", json=upd)
                            break
                        except ClickUpError as e:
                            # a just-created item is sometimes not visible yet
                            if attempt == 3 or "CHECK_048" not in str(e.body):
                                raise
                            time.sleep(1 + attempt)
            elif have[k]["resolved"] != want[k]["resolved"]:
                self.client.request("PUT", f"checklist/{cid}/checklist_item/{item_ids[key_str(k)]}", json={"resolved": bool(want[k]["resolved"])})

    # ---------------------------------------------------------- rename / move
    def _rename_note(self, tid: str, rel: str, note: Note, new_name: str, list_name: str) -> str:
        new_stem = self._unique_stem(new_name, list_name, tid, except_rel=rel)
        old_stem = Path(rel).stem
        aliases = [a for a in (note.get("aliases") or []) if a]
        if new_stem != new_name:
            note.set("aliases", [new_name] + [a for a in aliases if a != new_name and sanitize(str(a)) != old_stem])
        elif aliases and sanitize(str(aliases[0])) == old_stem:
            rest = aliases[1:]
            if rest:
                note.set("aliases", rest)
            else:
                note.delete("aliases")
        if new_stem == old_stem:
            return rel
        new_rel = f"{Path(rel).parent.as_posix()}/{new_stem}.md"
        self.writer.write_note(note, rel, "(before rename)")
        self.writer.move(rel, new_rel)
        self._move_attachments(old_stem, new_stem, rel, new_rel)
        self.act('rename "%s" -> "%s"', rel, new_rel)
        self.index.remove(rel)
        self.index.add(new_rel)
        self.index._cache[new_rel] = note
        note.path = Path(new_rel)
        self.id_to_rel[tid] = new_rel
        self._rewrite_links_everywhere(old_stem, new_stem, skip=new_rel)
        return new_rel

    def _move_note(self, tid: str, rel: str, note: Note, list_id: str) -> str:
        c = self.containers.get(list_id)
        if c is None:
            return rel
        target_dir = self._arch_parent(c.rel) if self._in_archive_dir(rel) else c.rel
        new_rel = f"{target_dir}/{Path(rel).name}"
        if new_rel == rel:
            return rel
        att_old = self._att_dir(rel)
        self.writer.write_note(note, rel, "(before move)")
        self.writer.move(rel, new_rel)
        stem = Path(rel).stem
        if (self.root / att_old).is_dir():
            self.writer.move(att_old, f"{c.rel}/{self.cfg.layout.attachments_dir}/{stem}")
            self._rewrite_attachment_props(note, att_old, f"{c.rel}/{self.cfg.layout.attachments_dir}/{stem}")
        self.act('move "%s" -> "%s" (task moved to list "%s")', rel, new_rel, c.name)
        self.index.remove(rel)
        self.index.add(new_rel)
        self.index._cache[new_rel] = note
        note.path = Path(new_rel)
        self.id_to_rel[tid] = new_rel
        return new_rel

    def _rewrite_links_everywhere(self, old: str, new: str, skip: str) -> None:
        needle = "[["
        for rel in list(self.index.notes):
            if rel == skip:
                continue
            p = self.root / rel
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if needle not in text or old not in text:
                continue
            new_text = rewrite_links(text, old, new)
            if new_text != text:
                n = Note.parse(new_text, rel)
                self.writer.write_note(n, rel, f"(link {old} -> {new})")
                self.index.forget(rel)
                self.act('update links in "%s": [[%s]] -> [[%s]]', rel, old, new)

    # ------------------------------------------------------------ attachments
    def _att_dir(self, rel: str) -> str:
        """Attachments live in the list folder (not its archive folder): <List>/_attachments/<stem>/."""
        lid = self._list_of_rel(rel)
        c = self.containers.get(lid) if lid else None
        base = c.rel if c else self._logical_parent(rel)
        return f"{base}/{self.cfg.layout.attachments_dir}/{Path(rel).stem}"

    def _relocate_note(self, tid: str, rel: str, note: Note, archived: bool) -> str:
        """Move a task note into or out of its list's archive folder."""
        lid = self._list_of_rel(rel)
        c = self.containers.get(lid) if lid else None
        base = c.rel if c else self._logical_parent(rel)
        new_rel = f"{self._arch_parent(base) if archived else base}/{Path(rel).name}"
        if new_rel == rel:
            return rel
        self.writer.write_note(note, rel, "(before archive move)")
        self.writer.move(rel, new_rel)
        if not archived:
            self.writer.rmdir(str(Path(rel).parent))  # empty archive folder
        self.act('move "%s" -> "%s" (%s)', rel, new_rel, "archived" if archived else "unarchived")
        self.index.remove(rel)
        self.index.add(new_rel)
        self.index._cache[new_rel] = note
        note.path = Path(new_rel)
        self.id_to_rel[tid] = new_rel
        return new_rel

    def _move_attachments(self, old_stem: str, new_stem: str, rel: str, new_rel: str) -> None:
        old_dir = f"{Path(self._att_dir(rel)).parent.as_posix()}/{old_stem}"
        if (self.root / old_dir).is_dir():
            new_dir = self._att_dir(new_rel)
            self.writer.move(old_dir, new_dir)
            note = self.index.note(new_rel) or None
            if note is not None:
                self._rewrite_attachment_props(note, old_dir, new_dir)

    def _rewrite_attachment_props(self, note: Note, old_dir: str, new_dir: str) -> None:
        vals = note.get(P["attachments"])
        if not isinstance(vals, list):
            return
        note.set(P["attachments"], [str(v).replace(old_dir + "/", new_dir + "/") for v in vals])

    def _sync_attachments(self, t: dict, note: Note, rel: str, pull: bool, push: bool) -> bool:
        if not self.cfg.attachments:
            return False
        from .attachments import sync_task_attachments

        return sync_task_attachments(self, t, note, rel, pull, push)
