# clickup-sync

Two-way sync between a ClickUp workspace and a directory of Markdown files, such as a folder inside an Obsidian vault. It runs as a long-lived service in a container. Edits on either side show up on the other within seconds to a minute.

## What syncs

| ClickUp | Filesystem |
|---|---|
| Space | `<Space>/` directory, plus folder note `<Space>/<Space>.md` |
| Folder | `<Space>/<Folder>/` (only real folders; ClickUp's hidden folders are skipped) |
| List | `<…>/<List>/` with folder note `<List>.md`, whose body is the list description (two-way), plus a generated `_INDEX.md` (see below) |
| Task / subtask | `<List>/<Task>.md`. Subtasks sit next to their parent and have `parent: "[[Parent]]"`. |
| Name | File name. When the name has characters a file name can't, the real name goes in `aliases`. |
| Status, priority, tags | `status`, `priority`, `tags` properties |
| Assignees | `assignees: ["[[Person]]"]`, linking to person notes. A top-level note with that name, or one in `Assignees/`, is used if it exists; otherwise one is created. Each person note carries `clickup_user_id`. |
| Start, due, closed, created dates | `start`, `due`, `completed`, `created` (`YYYY-MM-DD`, or `YYYY-MM-DDTHH:MM` when ClickUp has a time) |
| Dependencies and links | `blocked_by`, `blocking`, `links` as wikilinks |
| Archived | The item moves into its parent's `_archive/` folder: `<List>/_archive/<Task>.md`, `<Space>/_archive/<List>/`, `_archive/<Space>/` |
| Description | Note body (Markdown) |
| Checklists | `## Checklist` sections of `- [ ]` items, nested by indentation |
| Attachments | Files in `<List>/_attachments/<Task>/`, listed in `attachments` |
| Docs | `<location>/Docs/<Doc>/<Page>.md`, nested pages in subfolders. A doc attached to a task goes under the task's list. Workspace-level docs go in `Docs/` at the top (`workspace_docs`). Archived docs go in `Docs/_archive/` (ClickUp's API cannot archive docs, so this follows ClickUp). |

Each synced note gets `clickup_id` and `clickup_url` (`clickup_list_id`, `clickup_space_id` and so on for folder notes). Nothing else in a note is touched. Frontmatter is edited line by line, so key order, comments, quoting and line endings stay exactly as they were.

## How it decides what changed

For every synced field, the state database stores the value each side had at the last sync. A side has changed when its current value differs from its own stored value. This absorbs ClickUp's lossy Markdown round-trips: `- item` comes back as `*   item` and does not count as an edit. The merge then goes field by field:

- Changed on one side only: copied to the other side.
- Changed on both sides:
  - Tags, assignees and links are merged as sets.
  - Checklists are merged item by item.
  - Scalar fields go to the side edited most recently. The losing value is shown in a `> [!warning] Sync conflict` callout.
  - Descriptions are never auto-merged. The note keeps its own text, gets the ClickUp version in a callout, and is marked `sync_conflict: true`. Delete the callout and the flag when you've merged them; the next pass pushes your result.

### Indexes

Every level gets a generated `_INDEX.md` (named so it sorts first), so the whole workspace can be browsed from the top:

- `_INDEX.md` at the root links each space's index, in ClickUp's order, with archived spaces and workspace docs in their own sections.
- A space's or folder's `_INDEX.md` links its folders (with their lists nested), then its lists, each with its count of open tasks. It also links the docs at that level, followed by "Archived" and "Archived docs" sections.
- Every index starts with a link up to its parent's index and a link to the folder note.

Indexes link to each other with relative Markdown links (`[To Do List](<To Do List/_INDEX.md>)`), because every index has the same name. These work wherever the sync directory sits inside a vault, and in git web views. Task links stay wikilinks. Like list indexes, these files are rewritten when the structure changes.

#### List indexes

Each list folder gets a generated `_INDEX.md`, named so it sorts first in a folder view. It lists the list's tasks as links, in the order and grouping of the list's default ClickUp view: the same tasks (including tasks that live in another list but also appear in this one), the same order, the same status (or priority, assignee, tag) groups, with subtasks nested under their parents. The file is rewritten whenever the list changes, so edits to it are lost, and a comment at the top says so. If you delete it, it is regenerated.

### Closing, archiving and deleting

Closing and archiving are the soft delete. A closed task keeps its note where it is, with the closed `status` and a `completed` date. An archived item moves into an `_archive/` folder next to where it was, which mirrors how ClickUp hides archived items by default. Edits to closed and archived items sync like any other. Moving a note or list folder into or out of `_archive/` archives or unarchives it in ClickUp. ClickUp's API cannot archive spaces or folders, so for those the archive folder only follows ClickUp.

Deletion is real deletion on both sides:

- Deleting a task note deletes the task in ClickUp.
- Deleting a list's or folder's directory deletes it in ClickUp, with everything in it.
- Deleting something in ClickUp deletes its note or directory. Files the sync doesn't own are left in place.

The model assumes the sync directory is a git repository: "finished" lives in properties, and anything deleted is still in git history. To soften this, set `deletions.vault_deleted: archive` (archive in ClickUp instead) or `deletions.clickup_deleted: trash` (move to `.clickup-sync/trash/`).

Safety valve: if one pass would delete more than `deletions.max_per_pass` items in total, nothing is deleted. This protects against a vault mount that comes up empty. A directory counts as one item per task inside it. To go ahead, `POST /admin/confirm-deletions` or run with `--confirm-deletions`. In a `pull_only` space, a deleted note is restored from ClickUp instead.

## Running

```sh
cp config.example.yaml config.yaml          # edit
export CLICKUP_API_KEY=pk_...
uv run clickup-sync export-snapshot          # JSON backup of the whole workspace (read-only)
uv run clickup-sync --dry-run sync           # log what would change, change nothing
uv run clickup-sync pull                     # one pass, ClickUp -> files only
uv run clickup-sync sync                     # one full two-way pass
uv run clickup-sync serve                    # the service
```

Or use the container (see `docker-compose.example.yml`). It mounts the sync directory at `/vault`, a volume for state at `/data`, and the config at `/config/config.yaml`.

The service uses these change sources:

- A file watcher (inotify, or polling for network mounts) with debouncing.
- ClickUp polling for recently updated tasks every `poll_seconds`.
- A full reconciliation every `full_scan_minutes`, which also catches deletions.
- Optionally, ClickUp webhooks. These need a public HTTPS URL.

HTTP endpoints:

- `GET /healthz`, `GET /status`
- `POST /webhook`
- `POST /admin/resync` and `POST /admin/confirm-deletions`, accepted from private addresses only

## Limits worth knowing

- ClickUp's API can't turn a subtask back into a top-level task, can't delete attachments, can't move lists between folders, and can't archive spaces or folders. These are logged and left alone.
- Doc pages are not deleted in either direction.
- Free plans are limited to 100 requests per minute. The client throttles itself, so the first import of a large workspace takes a few minutes.
- Comments, time tracking, custom fields, goals and whiteboards are not synced.

## Development

```sh
uv sync
uv run pytest                 # unit tests and end-to-end scenarios against an in-memory fake ClickUp
uv run pytest -m live         # opt-in tests against a real scratch space (needs CLICKUP_API_KEY)
```
