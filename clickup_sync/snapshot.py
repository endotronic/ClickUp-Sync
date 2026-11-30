"""Export a complete JSON snapshot of a workspace: a read-only backup taken before any writes."""

from __future__ import annotations

import gzip
import json
import logging
import time
from pathlib import Path

from .api.client import ClickUpClient, ClickUpError

log = logging.getLogger(__name__)


def export_snapshot(client: ClickUpClient, team_id: str, out_dir: Path, *, full_tasks: bool = True) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    snap: dict = {"taken_at": int(time.time() * 1000), "team_id": team_id, "spaces": [], "docs": [], "errors": []}
    for archived in (False, True):
        for space in client.spaces(team_id, archived=archived):
            sid = space["id"]
            entry = {"space": space, "folders": [], "lists": []}
            for f_arch in (False, True):
                for folder in client.folders(sid, archived=f_arch):
                    entry["folders"].append(folder)
                    for l_arch in (False, True):
                        for lst in client.folder_lists(folder["id"], archived=l_arch):
                            entry["lists"].append(lst)
                for lst in client.folderless_lists(sid, archived=f_arch):
                    entry["lists"].append(lst)
            seen_lists = {}
            for lst in entry["lists"]:
                seen_lists[lst["id"]] = lst
            entry["lists"] = list(seen_lists.values())
            for lst in entry["lists"]:
                tasks = []
                for t_arch in (False, True):
                    tasks.extend(client.iter_list_tasks(lst["id"], archived=t_arch))
                if full_tasks:
                    detailed = []
                    for t in tasks:
                        try:
                            detailed.append(client.task(t["id"]))
                        except ClickUpError as e:
                            snap["errors"].append(f"task {t['id']}: {e}")
                            detailed.append(t)
                    tasks = detailed
                lst["_tasks"] = tasks
                log.info("snapshot: space %r list %r: %d tasks", space["name"], lst["name"], len(tasks))
            snap["spaces"].append(entry)
    try:
        for doc in client.iter_docs(team_id):
            try:
                doc["_pages"] = client.doc_pages(team_id, doc["id"])
            except ClickUpError as e:
                snap["errors"].append(f"doc {doc['id']}: {e}")
            snap["docs"].append(doc)
    except ClickUpError as e:
        snap["errors"].append(f"docs: {e}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"snapshot-{team_id}-{stamp}.json.gz"
    with gzip.open(path, "wt") as f:
        json.dump(snap, f)
    n = sum(len(l.get("_tasks", [])) for s in snap["spaces"] for l in s["lists"])
    log.info("snapshot written to %s (%d tasks, %d docs, %d errors)", path, n, len(snap["docs"]), len(snap["errors"]))
    return path
