# ClickUp Sync

Two-way sync between a ClickUp workspace and a directory of Markdown files, such as a folder inside an Obsidian vault.

The directory mirrors ClickUp's hierarchy: one folder per space, folder and list, and one note per task. Task properties live in YAML frontmatter, descriptions in the note body, and checklists as Markdown checkboxes. Generated `_INDEX.md` pages make the whole workspace browsable.

It runs as a long-lived service in a container. Edits on either side reach the other within seconds to a minute. Neither side is the "real" one, and an edit made on both sides is merged field by field, never silently dropped.

## Contents

- [Quick start](#quick-start)
- [What it looks like on disk](#what-it-looks-like-on-disk)
- [What syncs](#what-syncs)
- [Important behaviors](#important-behaviors)
- [Configuration](#configuration)
- [Running as a service](#running-as-a-service)
- [Not built yet](#not-built-yet)
- [Shortcomings and API limits](#shortcomings-and-api-limits)
- [How it works](#how-it-works)
- [Development](#development)

## Quick start

You need a ClickUp personal API token (`pk_…`, from *Settings → Apps*) and either [uv](https://docs.astral.sh/uv/) or Docker.

```sh
cp config.example.yaml config.yaml           # set vault_path, choose spaces
export CLICKUP_API_KEY=pk_...

uv run clickup-sync doctor                   # check the token, list spaces and how they'd sync
uv run clickup-sync export-snapshot          # read-only JSON backup of the whole workspace
uv run clickup-sync --dry-run sync           # log what would change; change nothing
uv run clickup-sync pull                     # one pass, ClickUp -> files only
uv run clickup-sync sync                     # one full two-way pass
uv run clickup-sync serve                    # the long-running service
```

A cautious first run looks like this:

1. Set every space to `mode: pull_only`.
2. `pull` into an empty directory.
3. Make that directory a git repository and commit.
4. Switch the spaces you trust to `two_way`.
5. Run `sync`, then review `git diff`.

To seed ClickUp from a plan, write it as a Markdown bullet outline and run `outline`:

```sh
uv run clickup-sync outline plan.md --into "Home" --priority normal --assignee me
```

- **Mapping:** top-level bullets become lists, and nested bullets become tasks and subtasks.
- **Links:** `[[note]]` links and URLs in a bullet are followed, and their contents become the task's description.
- **Order:** files are written in outline order, and the sync creates them in ClickUp in that order, which is the order ClickUp shows them in.
- **Re-runs:** re-running creates only what's missing. Existing items get the outline's priority, assignee, parent and linked description back. Their status, dates and checklists are left alone, and nothing outside the outline is touched.

Every command accepts `-c config.yaml`, `--env-file <file>` (loads `KEY=VALUE` secrets), `--vault`, `--state`, `--dry-run`, `--confirm-deletions` and `-v`.

## What it looks like on disk

```
<sync root>/
  _INDEX.md                         generated: links to every space's index
  Assignees/
    Jane Doe.md                     person note (type: person, clickup_user_id)
  Home/                             a space
    Home.md                         folder note: clickup_space_id, clickup_url
    _INDEX.md                       generated: folders, lists (with open-task counts), docs
    Projects/                       a ClickUp folder
      Projects.md
      _INDEX.md
      Kitchen remodel/              a list inside the folder
        ...
    Chores/                         a list
      Chores.md                     folder note; its body is the list description (two-way)
      _INDEX.md                     generated: the list's tasks in ClickUp's view order
      Fix the sink.md               a task
      Buy parts.md                  a subtask (parent: "[[Fix the sink]]")
      _attachments/Fix the sink/    the task's attachments
      _archive/Old idea.md          an archived task
    Docs/Plan/Overview.md           a ClickUp Doc and its page
    _archive/Errands/               an archived list
```

A task note:

```markdown
---
type: task
status: in progress
priority: high
assignees:
  - "[[Jane Doe]]"
tags: [plumbing]
start: 2026-12-01
due: 2026-12-15T17:00
parent: "[[Kitchen remodel]]"
blocked_by:
  - "[[Buy parts]]"
created: 2026-11-29
clickup_id: 86b0x3k2a
clickup_url: https://app.clickup.com/t/86b0x3k2a
---
Call the plumber about the slow drain.

## Checklist
- [x] Get quotes
- [ ] Book a time
  - [ ] Confirm the date
```

## What syncs

| ClickUp | Filesystem | Direction |
|---|---|---|
| Space | `<Space>/` plus folder note `<Space>/<Space>.md` | both (create, delete) |
| Folder | `<Space>/<Folder>/` plus folder note. ClickUp's hidden folders are not shown. | both (create, delete) |
| List | `<…>/<List>/` plus folder note. The note body is the list description. | both |
| Task, subtask | `<List>/<Task>.md`. Subtasks sit next to their parent with `parent: "[[…]]"`. | both |
| Name | File name; the real name goes in `aliases` when it has characters a file name can't | both (renames update wikilinks across the directory) |
| Status | `status`, verbatim, or translated with `status_map` | both |
| Priority | `priority`: `urgent`, `high`, `normal` or `low` (`priority_map`) | both |
| Assignees | `assignees` as `[[Person]]` links to person notes | both |
| Tags | `tags` | both |
| Start and due dates | `start`, `due` as `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM` | both |
| Date closed, date created | `completed`, `created` | from ClickUp |
| Dependencies | `blocked_by`, `blocking` (wikilinks) | both |
| Linked tasks | `links` (wikilinks) | both |
| Description | Note body (Markdown) | both |
| Checklists | `## Checklist` sections of `- [ ]` items, nested by indentation | both |
| Attachments | Files in `<List>/_attachments/<Task>/`, listed in `attachments` | both (deletions only from ClickUp) |
| Archived | The item moves into its parent's `_archive/` folder | tasks and lists both ways; spaces, folders and docs from ClickUp |
| Docs | `<location>/Docs/<Doc>/<Page>.md`, nested pages in subfolders | page names and content both ways; new docs and pages from the vault |
| List order and view | Generated `_INDEX.md` per list | from ClickUp |

Each synced note gets `clickup_id` and `clickup_url`. Folder notes get `clickup_space_id`, `clickup_folder_id` or `clickup_list_id`, and doc pages get `clickup_doc_id` and `clickup_page_id`. These IDs are the link between a file and its ClickUp object. Renaming or moving a file never breaks that link.

## Important behaviors

### Your notes are left as you wrote them

Frontmatter is edited line by line. Only the keys the sync changes are rewritten; key order, comments, quoting, blank lines and line endings stay as they were. Properties you add are kept. The sync never adds empty properties, and it writes files atomically (a temporary file, then a rename), so another sync tool never sees a half-written file.

### Merging and conflicts

For every field, the state database remembers the value each side had at the last sync. A side counts as changed only when its current value differs from that remembered value. This also absorbs ClickUp's lossy Markdown round trip: `- item` comes back as `*   item` and is not treated as an edit.

| Vault | ClickUp | Result |
|---|---|---|
| changed | unchanged | pushed to ClickUp |
| unchanged | changed | pulled into the note |
| changed | changed | merged (see below) |

When both sides changed:

- Tags, assignees, dependencies and links are merged as sets.
- Checklists are merged item by item. Additions from both sides are kept, and a tick on either side wins.
- Single-value fields (status, priority, dates, name) go to the side edited most recently. This is configurable with `conflicts_simple`. The losing value is recorded in a `> [!warning] Sync conflict` callout in the note.
- Descriptions are never merged automatically. The note keeps its own text, gains the ClickUp version in a callout, and is marked `sync_conflict: true`. Merge the two by hand, then delete the callout and the flag; the next pass pushes your result.

### Closing, archiving and deleting

Closing and archiving are the soft delete. A closed task keeps its note where it is, with the closed `status` and a `completed` date. An archived item moves into an `_archive/` folder beside where it was, which mirrors how ClickUp hides archived items. Moving a note or list folder into or out of `_archive/` archives or unarchives it in ClickUp.

Deletion is real deletion on both sides:

- Deleting a task note deletes the task in ClickUp.
- Deleting a list's or folder's directory deletes it in ClickUp, with everything in it.
- Deleting something in ClickUp deletes its note or directory. Files the sync doesn't own are left in place.

This assumes the sync directory is a git repository. "Finished" is represented by status and archive folders, and anything deleted is still in git history. To soften this, set `deletions.vault_deleted: archive` (archive in ClickUp instead of deleting) or `deletions.clickup_deleted: trash` (move to `.clickup-sync/trash/`).

There is also a safety valve. If one pass would delete more than `deletions.max_per_pass` items in total, nothing is deleted and the service reports `deletion_hold`. A directory counts as one item per task inside it, and deleting a whole space always needs confirmation. This guards against a mount that comes up empty. To go ahead, `POST /admin/confirm-deletions` or run with `--confirm-deletions`.

### Generated `_INDEX.md` pages

Every level gets an `_INDEX.md`, named so it sorts first in a folder view. Each one starts with a link up to its parent's index and a link to the folder note.

- **Root:** spaces in ClickUp's order. Archived spaces, workspace-level docs and archived docs get their own sections.
- **Space or folder:** its folders (with their lists nested) and lists, each with its open-task count, then its docs and its archived items.
- **List:** the list's tasks as links, matching the list's default ClickUp view. That means the same tasks (including tasks from another list that also appear in this one), the same order, the same grouping by status, priority, assignee or tag, and subtasks nested under their parents.

Index files are rewritten whenever what they show changes; a comment at the top says so. Edits to them are lost, and a deleted index is regenerated. Indexes link to each other with relative Markdown links (`[Chores](<Chores/_INDEX.md>)`), because every index has the same name. These links work wherever the sync directory sits inside a vault, and on git hosting sites.

### Names and links

- **Unique task notes:** note names are unique across the sync directory, because wikilinks resolve by name. A clash is resolved by appending the list name, then the task ID. Directories only need unique names among their siblings, and names that differ only in case count as a clash, because they collide on Windows and macOS.
- **Renames:** renaming a task in ClickUp renames the file and updates `[[links]]` to it throughout the directory. Renaming the file renames the task.
- **Moves:**
  - Moving a note to another list's folder moves the task.
  - Moving a task in ClickUp moves the file.
  - A folder you move locally stays linked, but ClickUp's API cannot move lists between folders.
- **Ambiguous links:** when a name is ambiguous, the sync resolves a link to the note in the same folder, as Obsidian does.

### People

Assignees are wikilinks to person notes. A note with the person's name at the top of the sync directory or in `Assignees/` is used. If there is none, one is created with `type: person` and `clickup_user_id`. Matching uses `clickup_user_id`, so person notes can be renamed. Names that aren't workspace members are left as plain text.

### Tasks in several lists

ClickUp can show one task in several lists. The note lives in the task's home list. Other lists only link to it from their `_INDEX.md`, so nothing is duplicated.

### Safety and dry runs

`--dry-run` (or `dry_run: true`) logs every intended change as `DRY-RUN would …` and touches neither ClickUp nor the files nor the state database. `pull` never writes to ClickUp, and `push` never writes files.

A dry run can't show the effect of folder moves (archiving, moving lists) accurately, because it doesn't perform them. For those, a git-tracked real run followed by `git diff` is the better preview.

Losing the state database is recoverable. Notes are re-linked through their `clickup_id`, and unlinked notes are matched by title within their list.

## Configuration

One YAML file, plus the token from the environment (`CLICKUP_API_KEY`, or `CLICKUP_TOKEN`). `config.example.yaml` documents every option. The most important ones:

```yaml
vault_path: /vault
state_path: /data/state.sqlite
spaces:                       # or: all
  - name: Home
    mode: two_way             # two_way | pull_only | push_only
  - name: Work
    mode: pull_only
    status_map: {todo: "to do", doing: "in progress", done: complete}
create_spaces: false          # create spaces for new top-level directories
workspace_docs: auto          # docs that belong to no space -> <root>/Docs/
layout:
  include_closed: true
  include_archived: true
  archive_dir: _archive
  people_dir: Assignees
  generate_list_notes: true   # the _INDEX.md pages
changes:
  watch: inotify              # inotify | poll | off
  poll_seconds: 60
  full_scan_minutes: 15
  webhooks_enabled: false
deletions:
  vault_deleted: delete       # delete | archive | ignore
  clickup_deleted: delete     # delete | trash | ignore
  max_per_pass: 5
```

## Running as a service

```sh
docker build -t clickup-sync .
docker compose -f docker-compose.example.yml up -d
```

The container runs as a non-root user and mounts three paths:

| Mount | Contents |
|---|---|
| `/vault` | the sync directory |
| `/data` | the state database |
| `/config/config.yaml` | the configuration |

Run it as the user that owns the vault files (`user:` in compose).

The service learns about changes from these sources:

- **A file watcher.** It uses inotify, or polling for network and bind mounts where inotify is unreliable, and waits until a burst of saves has settled.
- **ClickUp polling** for recently updated tasks, every `poll_seconds`. This costs 1–2 requests.
- **A full reconciliation** every `full_scan_minutes`, which also notices deletions made in ClickUp.
- **ClickUp webhooks**, optional. They need a public HTTPS URL (`changes.public_url`). The service registers one workspace webhook for that URL and keeps its secret in the state database. On every full scan it checks the registration's health with ClickUp. It replaces a webhook ClickUp has suspended, or one whose secret was lost with the state database. It never touches webhooks for other URLs. Deliveries trigger an immediate targeted pass, including for deletions, and polling continues as a fallback.

One worker applies changes in order, so the watcher and ClickUp never race over the same note. The service's own writes are recognized by their content, so they don't trigger another round of changes.

HTTP endpoints:

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | 200 when the last pass succeeded and ClickUp answered recently |
| `GET /status` | last passes, queue depth, recent actions, open conflicts, deletion hold. JSON, or text in a browser. |
| `POST /webhook` (or `webhook_path`) | ClickUp webhook deliveries, checked against `X-Signature` |
| `POST /admin/resync` | queue a full reconciliation; private addresses only |
| `POST /admin/confirm-deletions` | release the deletion hold; private addresses only |

## Not built yet

- Comments, custom fields, time tracking, goals, whiteboards and chat.
- Stories and custom task types (milestones and the like). Tasks of other types sync as plain tasks.
- Adding a task to an additional list from the vault. Multi-list tasks are shown, not edited.
- Status, dates and priority of lists, folders and spaces.
- Deleting docs or doc pages, in either direction.
- Folder-level mapping options. For example, merging all lists in a folder into one project.
- A status page beyond the plain `/status` endpoint.

## Shortcomings and API limits

**Things ClickUp's public API cannot do**, so the sync logs them and leaves them alone:

- Archive spaces, folders or docs.
- Move a list between folders.
- Reorder lists. Every list's `orderindex` is 0, and updates ignore it. New lists are created in the order their notes were written, but if the sidebar order is wrong, drag them in ClickUp.
- Reorder tasks. There is no endpoint for manual order. New tasks are created in the order their notes were written, and ClickUp shows them in that order. Later reordering has to be done in ClickUp.
- Turn a subtask back into a top-level task.
- Delete attachments or doc pages.
- Read some legacy docs, which return 403.

**Known shortcomings:**

- **Description formatting from ClickUp.** When a description is edited in ClickUp, the note gets ClickUp's rendering: blank lines between paragraphs dropped, `*   ` bullets, `_italic_`. Edits made locally keep their formatting.
- **Late deletion detection.** Deletions in ClickUp are noticed on the next full reconciliation, not the next poll, unless webhooks are on.
- **Dates without times.** ClickUp's API doesn't say whether a date has a time. Dates stored at 04:00 local time, which is how ClickUp stores all-day dates, are treated as all-day.
- **Rejected statuses.** A status that doesn't exist in the task's list is rejected by ClickUp. The sync logs a warning and leaves the two sides different until one of them changes.
- **Checklist items are matched by text,** so renaming one counts as deleting it and adding another.
- **Conflict callouts accumulate** until you delete them.
- **Rate limits.** Free plans allow 100 requests per minute. The client throttles itself, so a first import of about 1,000 tasks takes several minutes, mostly fetching each task's attachments. Later passes only re-read what changed.
- **Not tested** alongside Obsidian Sync or Syncthing, or on Windows and macOS file systems. Case clashes are handled in code, but not tested on those systems.

## How it works

```
                ┌──────────────────────── container ───────────────────────────┐
 ClickUp ─webhook─▶ HTTP endpoint ─┐                                           │
 ClickUp ◀──REST───  API client ◀──┼─▶ queue ─▶ reconciler ─▶ notes layer ─▶│─▶ sync directory
 sync dir ─inotify/poll─▶ watcher ─┘      ▲          │                         │
                         poller / full scan          ▼                         │
                                              state DB (SQLite)                │
                └──────────────────────────────────────────────────────────────┘
```

| Module | Role |
|---|---|
| `clickup_sync/api/client.py` | REST client for the v2 and v3 APIs. Paces itself by the rate-limit headers, backs off on 429 and 5xx, and in dry-run mode logs writes instead of sending them. |
| `clickup_sync/notes/note.py` | Parses and writes notes. Frontmatter is edited line by line so untouched bytes stay put. Writes are atomic. |
| `clickup_sync/notes/body.py` | Splits a note body into description, checklist sections and conflict callouts. |
| `clickup_sync/mapping.py` | Converts a ClickUp task and a note to one comparable form (dates, priorities, statuses, people, links), and back. |
| `clickup_sync/merge.py` | Field-level three-way merge. The base stores each side's own last value, which makes lossy round trips harmless. |
| `clickup_sync/engine.py` | One reconciliation pass: <ul><li>structure (spaces, folders and lists: matching, creating, moving, archiving, deleting)</li><li>tasks (matching by ID, then by title)</li><li>planned deletions behind the safety valve</li><li>creation in both directions</li><li>merging</li><li>renames with link rewriting</li><li>moves</li></ul> |
| `clickup_sync/attachments.py`, `docs.py` | Attachments and ClickUp Docs. |
| `clickup_sync/listnote.py` | Generates the `_INDEX.md` pages. |
| `clickup_sync/state/db.py` | SQLite state: object ID ↔ path, the per-field base, file hashes, checklist and attachment IDs. Read-only in dry runs. |
| `clickup_sync/service.py` | The long-running service: watcher, poller, webhook verification, HTTP endpoints, one worker thread. |
| `clickup_sync/cli.py` | Command-line entry point. |

A pass works like this:

1. Fetch the tree from ClickUp. A full pass fetches everything. Between full passes, a cached tree is updated with recently changed tasks.
2. Scan the sync directory.
3. Reconcile structure, then tasks.
4. Plan deletions and execute them if they are under the limit.
5. Create, merge and write.
6. Regenerate the indexes.

Unchanged items are skipped quickly: when a note's hash matches the stored one and the ClickUp copy matches its stored state, nothing is parsed or sent. Representation changes carry a layout version. When it changes, the next pass revisits every note once to migrate it.

## Development

```sh
uv sync
uv run pytest            # unit tests and end-to-end scenarios against an in-memory fake ClickUp
uv run pytest -m live    # opt-in tests against a real scratch space (needs CLICKUP_API_KEY)
```

- **Fake server:** `tests/fake_clickup.py` implements the endpoints the sync uses, behind `httpx.MockTransport`, including ClickUp's Markdown re-rendering.
- **Live tests:** they create a space named `zz-clickup-sync-test` and `[cs-test]` lists inside it, deleting the lists afterwards. `scripts/cleanup_test.py --yes` removes the space.
- **Snapshots:** `export-snapshot` writes a gzipped JSON copy of the whole workspace, including archived items. Take one before letting the sync write to a workspace for the first time.
