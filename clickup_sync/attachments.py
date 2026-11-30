"""Task attachments <-> files in <list>/_attachments/<task note stem>/."""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING

from .api.client import ClickUpError
from .mapping import P
from .naming import sanitize

if TYPE_CHECKING:
    from .engine import Engine
    from .notes.note import Note

log = logging.getLogger("clickup_sync")


def _file_name(att: dict, taken: set[str]) -> str:
    title = att.get("title") or f"attachment-{att['id']}"
    stem, dot, ext = title.rpartition(".")
    if not dot:
        stem, ext = title, att.get("extension") or ""
    name = sanitize(stem) + (f".{sanitize(ext)}" if ext else "")
    if name.casefold() in taken:
        name = f"{sanitize(stem)} ({att['id'][:8]})" + (f".{ext}" if ext else "")
    return name


def sync_task_attachments(engine: "Engine", t: dict, note: "Note", rel: str, pull: bool, push: bool) -> bool:
    """Returns True if the note's frontmatter changed."""
    if "attachments" not in t:
        # List endpoints omit attachments. Only fetch the task when something could have changed:
        # ClickUp bumps date_updated when an attachment is added, and local files are checked here.
        row0 = engine.db.get("task", t.get("id") or "")
        d0 = root0 = engine.root / engine._att_dir(rel)
        local0 = {p.name for p in d0.iterdir() if p.is_file() and not p.name.startswith(".")} if root0.is_dir() else set()
        if (
            row0
            and row0.remote_updated == int(t.get("date_updated") or 0)
            and set((row0.extra or {}).get("att_files") or {}) == local0
        ):
            return False
        if engine.cfg.dry_run or not t.get("id"):
            return False
        try:
            t.update({"attachments": engine.client.task(t["id"]).get("attachments") or []})
        except ClickUpError as e:
            log.warning("%s: could not fetch attachments: %s", rel, e)
            return False
    root = engine.root
    att_dir = engine._att_dir(rel)
    row = engine.db.get("task", t["id"])
    extra = dict(row.extra) if row else {}
    files: dict[str, str] = dict(extra.get("att_files") or {})  # file name -> attachment id
    ignored: set[str] = set(extra.get("att_ignored") or [])
    remote = {a["id"]: a for a in t.get("attachments") or [] if not a.get("deleted")}
    by_id = {v: k for k, v in files.items()}
    on_disk = {p.name for p in (root / att_dir).iterdir() if p.is_file() and not p.name.startswith(".")} if (root / att_dir).is_dir() else set()
    changed_state = False

    # tracked files deleted locally: ClickUp's API cannot delete attachments, so stop tracking them
    for name, aid in list(files.items()):
        if name not in on_disk:
            if aid in remote:
                log.warning("%s: attachment %s was deleted locally; ClickUp's API cannot delete attachments, so it stays in ClickUp", rel, name)
                ignored.add(aid)
            del files[name]
            changed_state = True

    # remote attachments removed: trash the local copy
    for aid in list(by_id):
        if aid not in remote and by_id[aid] in on_disk and pull:
            name = by_id[aid]
            engine.writer.trash(f"{att_dir}/{name}")
            engine.act("move attachment %s/%s to trash: removed in ClickUp", att_dir, name)
            files.pop(name, None)
            on_disk.discard(name)
            changed_state = True

    # download new remote attachments
    if pull:
        taken = {n.casefold() for n in on_disk}
        for aid, a in remote.items():
            if aid in files.values() or aid in ignored:
                continue
            url = a.get("url_w_host") or a.get("url")
            if not url:
                continue
            name = _file_name(a, taken)
            dest = f"{att_dir}/{name}"
            if engine.cfg.dry_run:
                engine.act("download attachment %s", dest)
            else:
                try:
                    engine.client.download(url, root / dest)
                except (ClickUpError, OSError) as e:
                    log.warning("%s: could not download attachment %s: %s", rel, a.get("title"), e)
                    continue
                engine.act("download attachment %s", dest)
            engine.stats["attachments downloaded"] += 1
            files[name] = aid
            taken.add(name.casefold())
            on_disk.add(name)
            changed_state = True

    # upload new local files
    if push:
        for name in sorted(on_disk - set(files)):
            path = root / att_dir / name
            if engine.cfg.dry_run:
                engine.act("upload attachment %s", f"{att_dir}/{name}")
                continue
            try:
                with open(path, "rb") as f:
                    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
                    r = engine.client.request("POST", f"task/{t['id']}/attachment", files={"attachment": (name, f, ctype)})
            except (ClickUpError, OSError) as e:
                log.error("%s: could not upload %s: %s", rel, name, e)
                engine.stats["errors"] += 1
                continue
            engine.act("upload attachment %s", f"{att_dir}/{name}")
            engine.stats["attachments uploaded"] += 1
            if r.get("id"):
                files[name] = r["id"]
                changed_state = True

    if changed_state and not engine.cfg.dry_run:
        extra["att_files"] = files
        extra["att_ignored"] = sorted(ignored)
        engine.db.update("task", t["id"], extra=extra)

    # frontmatter property: links to the files
    prefix = f"{engine.cfg.layout.attachments_dir}/{Path(rel).stem}"
    want = [f"[[{prefix}/{n}]]" for n in sorted(on_disk if not engine.cfg.dry_run else files)]
    have = note.get(P["attachments"])
    if want and have != want:
        return note.set(P["attachments"], want)
    if not want and have:
        return note.delete(P["attachments"])
    return False
