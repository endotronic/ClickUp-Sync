"""Configuration: one YAML file plus secrets from the environment."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from ruamel.yaml import YAML

Mode = Literal["two_way", "pull_only", "push_only"]


class SpaceConfig(BaseModel):
    """One ClickUp Space that syncs. Match by id, or by name (folder name defaults to the space name)."""

    name: str | None = None
    id: str | None = None
    folder: str | None = None  # directory name under sync root; defaults to the (sanitized) space name
    mode: Mode = "two_way"
    status_map: dict[str, str] | None = None  # overrides the default map for this space


class ChangesConfig(BaseModel):
    watch: Literal["inotify", "poll", "off"] = "inotify"
    debounce_seconds: float = 3.0
    full_scan_minutes: float = 5.0
    poll_seconds: float = 60.0
    webhooks_enabled: bool = False
    public_url: str | None = None  # what ClickUp POSTs to, e.g. https://sync.example.com/webhooks/clickup
    webhook_path: str | None = None  # path the service listens on; defaults to public_url's path


class DeletionConfig(BaseModel):
    # Archiving and closing are the "soft delete"; they sync as properties. A real deletion on one
    # side is a real deletion on the other (keep the vault in git to get history back).
    vault_deleted: Literal["delete", "archive", "ignore"] = "delete"
    clickup_deleted: Literal["delete", "trash", "ignore"] = "delete"
    max_per_pass: int = 5


class LayoutConfig(BaseModel):
    """How the filesystem is laid out. Defaults suit Obsidian."""

    folder_notes: bool = True  # <Dir>/<Dir>.md holds metadata for spaces, folders and lists
    attachments_dir: str = "_attachments"
    docs_dir: str = "Docs"
    checklist_heading: str = "Checklist"  # used when a task has a single checklist with this (or default) name
    include_closed: bool = True
    include_archived: bool = True  # archived spaces/folders/lists/tasks sync, marked `archived: true`
    task_type: str | None = "task"  # value written to `type:` on task notes; None to omit
    list_type: str | None = "list"
    folder_type: str | None = "folder"
    space_type: str | None = "space"
    doc_type: str | None = "doc"
    # Archived items live in an archive subfolder of their parent (<List>/_archive/<Task>.md,
    # <Space>/_archive/<List>/, _archive/<Space>/), mirroring how ClickUp hides them by default.
    archive_dir: str = "_archive"
    # Assignees are wikilinks to person notes. A note named after the person anywhere at the top
    # of the sync root or in people_dir is used; otherwise one is created in people_dir.
    assignee_links: bool = True
    people_dir: str = "Assignees"
    person_type: str | None = "person"
    # Each list folder gets a generated index (<List>/_INDEX.md): the list's tasks as links, in the
    # order and grouping of the list's default ClickUp view. It is rewritten on every change.
    generate_list_notes: bool = True
    list_index_file: str = "_INDEX.md"
    list_view_refresh_minutes: float = 60.0


class Config(BaseModel):
    vault_path: Path = Path("/vault")
    state_path: Path = Path("/data/state.sqlite")
    workspace_id: str | None = None
    token: str | None = Field(default=None, exclude=True)
    spaces: list[SpaceConfig] | Literal["all"] = "all"
    default_mode: Mode = "two_way"  # mode for spaces when `spaces: all` (and for workspace docs on "auto")
    create_spaces: bool = False  # create spaces in ClickUp for new top-level vault folders
    changes: ChangesConfig = ChangesConfig()
    deletions: DeletionConfig = DeletionConfig()
    layout: LayoutConfig = LayoutConfig()
    status_map: dict[str, str] = {}  # vault value -> ClickUp status; empty = verbatim
    priority_map: dict[str, int] = {"urgent": 1, "high": 2, "normal": 3, "low": 4}
    docs: bool = True
    # Docs at the workspace level (not in any space) sync to <vault>/Docs/. "auto" = two_way when
    # spaces is "all", otherwise off.
    workspace_docs: Literal["auto", "two_way", "pull_only", "push_only", "off"] = "auto"
    attachments: bool = True
    conflicts_simple: Literal["newest_wins", "vault_wins", "clickup_wins"] = "newest_wins"
    dry_run: bool = False
    log_level: str = "INFO"
    http_port: int = 8080
    timezone: str | None = None  # IANA name; defaults to TZ env / system local

    def space_for(self, space_id: str, name: str) -> SpaceConfig | None:
        if self.spaces == "all":
            return SpaceConfig(id=space_id, name=name, mode=self.default_mode)
        for s in self.spaces:
            if s.id and str(s.id) == str(space_id):
                return s
            if not s.id and s.name and s.name.casefold() == name.casefold():
                return s
        return None


def load_config(path: str | Path | None, overrides: dict | None = None) -> Config:
    data: dict = {}
    if path:
        p = Path(path)
        if p.exists():
            data = YAML(typ="safe").load(p.read_text()) or {}
    data.update({k: v for k, v in (overrides or {}).items() if v is not None})
    cfg = Config.model_validate(data)
    cfg.token = cfg.token or os.environ.get("CLICKUP_API_KEY") or os.environ.get("CLICKUP_TOKEN")
    if not cfg.workspace_id:
        cfg.workspace_id = os.environ.get("CLICKUP_WORKSPACE_ID")
    return cfg


def load_env_file(path: str | Path) -> None:
    """Load KEY=VALUE lines into os.environ (does not override existing values)."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
