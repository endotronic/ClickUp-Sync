# clickup-sync

Two-way sync between a ClickUp workspace and a directory of Markdown files, such as a folder inside an Obsidian vault. It runs as a long-lived service in a container. Edits on either side show up on the other within seconds to a minute.

## What syncs

| ClickUp | Filesystem |
|---|---|
| Space | `<Space>/` directory, plus folder note `<Space>/<Space>.md` |
| Folder | `<Space>/<Folder>/` (only real folders; ClickUp's hidden folders are skipped) |
| List | `<…>/<List>/` with folder note `<List>.md`. The list description is the note body. |
| Task / subtask | `<List>/<Task>.md`. Subtasks sit next to their parent and have `parent: "[[Parent]]"`. |
| Name | File name. When the name has characters a file name can't, the real name goes in `aliases`. |
| Status, priority, assignees, tags | `status`, `priority`, `assignees`, `tags` properties |
| Start, due, closed, created dates | `start`, `due`, `completed`, `created` (`YYYY-MM-DD`, or `YYYY-MM-DDTHH:MM` when ClickUp has a time) |
| Dependencies and links | `blocked_by`, `blocking`, `links` as wikilinks |
| Description | Note body (Markdown) |
| Checklists | `## Checklist` sections of `- [ ]` items, nested by indentation |
| Attachments | Files in `<List>/_attachments/<Task>/`, listed in `attachments` |
| Docs | `<location>/Docs/<Doc>/<Page>.md`. Nested pages go in subfolders. |

Each synced note gets `clickup_id` and `clickup_url` (`clickup_list_id`, `clickup_space_id` and so on for folder notes). Nothing else in a note is touched. Frontmatter is edited line by line, so key order, comments, quoting and line endings stay exactly as they were.

## How it decides what changed

For every synced field, the state database stores the value each side had at the last sync. A side has changed when its current value differs from its own stored value. This absorbs ClickUp's lossy Markdown round-trips: `- item` comes back as `*   item` and does not count as an edit. The merge then goes field by field:

- Changed on one side only: copied to the other side.
- Changed on both sides:
  - Tags, assignees and links are merged as sets.
  - Checklists are merged item by item.
  - Scalar fields go to the side edited most recently. The losing value is shown in a `> [!warning] Sync conflict` callout.
  - Descriptions are never auto-merged. The note keeps its own text, gets the ClickUp version in a callout, and is marked `sync_conflict: true`. Delete the callout and the flag when you've merged them; the next pass pushes your result.

Deleting a note archives the task. Deleting a task moves the note to `.clickup-sync/trash/`. If a single pass would delete more than `deletions.max_per_pass` items, nothing is deleted until you `POST /admin/confirm-deletions`. This protects against a vault mount that comes up empty.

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

- ClickUp's API can't turn a subtask back into a top-level task, and can't delete attachments. Both are logged and left alone.
- Free plans are limited to 100 requests per minute. The client throttles itself, so the first import of a large workspace takes a few minutes.
- Comments, time tracking, custom fields, goals and whiteboards are not synced.

## Development

```sh
uv sync
uv run pytest                 # unit tests and end-to-end scenarios against an in-memory fake ClickUp
uv run pytest -m live         # opt-in tests against a real scratch space (needs CLICKUP_API_KEY)
```
