"""Turn a Markdown bullet outline into list folders and task notes, idempotently.

    - List A                 -> <space>/List A/ (folder note List A.md, type: list)
        - Task 1             -> <space>/List A/Task 1.md
            - Subtask 1a     -> <space>/List A/Subtask 1a.md, parent: "[[Task 1]]"

The running sync service (or `clickup-sync sync`) then creates them in ClickUp, in the order they
appear in the outline: notes are written in outline order and new notes are created in ClickUp in
the order they were written, which is the order ClickUp shows them in.

Links in a bullet are followed and their contents become the task's description: `[[note]]`
(looked up next to the outline, then anywhere in the sync directory) and `[text](https://...)` or
bare URLs (fetched). The link itself is removed from the task's name.

Re-running is safe. An item that already exists (same name, case-insensitive, in that list) is
brought in line with the outline:
- its priority, assignee, parent and linked description are set to the outline's values
- its status, dates, checklists and anything else are left alone
Nothing that isn't in the outline is ever changed or deleted.
"""

from __future__ import annotations

import html
import logging
import os
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

from .config import Config
from .mapping import PRIORITY_IDS, note_title
from .naming import sanitize
from .notes.body import normalize_md, parse_body, render_body
from .notes.note import Note
from .vault import VaultIndex, is_ignored_name, name_taken

log = logging.getLogger("clickup_sync")

BULLET = re.compile(r"^([ \t]*)[-*+][ \t]+(.*\S)[ \t]*$")
WIKILINK = re.compile(r"\[\[([^\]|#]+)(#[^\]|]*)?(?:\|([^\]]*))?\]\]")
MDLINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
BARE_URL = re.compile(r"(?<![(<])\bhttps?://[^\s)>\]]+")


@dataclass
class Item:
    text: str
    children: list["Item"] = field(default_factory=list)


def parse_outline(text: str) -> list[Item]:
    """Bullet lines only (`-`, `*` or `+`), nested by indentation (tabs or spaces); prose is ignored."""
    roots: list[Item] = []
    stack: list[tuple[int, Item]] = []
    in_fence = False
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        m = BULLET.match(line)
        if in_fence or not m:
            continue
        indent = len(m.group(1).expandtabs(4))
        item = Item(m.group(2))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        (stack[-1][1].children if stack else roots).append(item)
        stack.append((indent, item))
    return roots


def split_links(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Return the name without link syntax and the links: ("note", target) or ("url", url)."""
    links: list[tuple[str, str]] = []

    def wiki(m: re.Match) -> str:
        links.append(("note", m.group(1).strip()))
        return "\0"

    def md(m: re.Match) -> str:
        links.append(("url", m.group(2)))
        return m.group(1)

    s = WIKILINK.sub(wiki, text)
    s = MDLINK.sub(md, s)
    for u in BARE_URL.findall(s):
        links.append(("url", u))
    s = BARE_URL.sub("\0", s)
    # A removed link between two sentences ("…by size [[X]] Donate it.") becomes a sentence break.
    s = re.sub(r"(\w)\s*\0\s*(?=[A-Z])", r"\1. ", s)
    s = s.replace("\0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s, links


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "nav", "footer", "header"):
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr", "div"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "nav", "footer", "header") and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def fetch_url(url: str, limit: int = 20000) -> str:
    import httpx

    r = httpx.get(url, follow_redirects=True, timeout=20, headers={"User-Agent": "clickup-sync-outline"})
    r.raise_for_status()
    ctype = r.headers.get("content-type", "")
    if "html" in ctype:
        p = _Text()
        p.feed(r.text)
        text = re.sub(r"\n\s*\n+", "\n\n", "".join(p.parts)).strip()
        title = html.unescape(p.title.strip())
        body = (f"**{title}**\n\n" if title else "") + text
    else:
        body = r.text
    if len(body) > limit:
        body = body[:limit].rstrip() + "\n\n…"
    return f"Source: {url}\n\n{body.strip()}"


def _strip_frontmatter(text: str) -> str:
    return Note.parse(text).body


@dataclass
class Plan:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: int = 0
    warnings: list[str] = field(default_factory=list)


class OutlineWriter:
    def __init__(
        self,
        cfg: Config,
        into: str,
        *,
        base_dir: Path,
        priority: str | None = None,
        assignee: str | None = None,
        status: str | None = None,
        fetch: Callable[[str], str] = fetch_url,
    ):
        self.cfg = cfg
        self.root = Path(cfg.vault_path)
        self.space_dir = self.root / into
        self.base_dir = base_dir
        self.priority = priority
        self.assignee = assignee
        self.status = status
        self.fetch = fetch
        self.dry_run = cfg.dry_run
        self.plan = Plan()
        self.index = VaultIndex.scan(self.root)
        self._clock = time.time()

    # ------------------------------------------------------------- helpers
    def _tick(self) -> float:
        """Strictly increasing mtimes, so the sync creates items in outline order."""
        self._clock = max(self._clock + 0.01, time.time())
        return self._clock

    def _write(self, note: Note, rel: str, new: bool) -> None:
        if self.dry_run:
            log.info("DRY-RUN would %s %s", "create" if new else "update", rel)
            return
        note.write(self.root / rel)
        if new:
            t = self._tick()
            os.utime(self.root / rel, (t, t))
        self.index.add(rel)

    def _local_priority(self) -> str | None:
        if not self.priority:
            return None
        pid = PRIORITY_IDS.get(self.priority.casefold())
        for local, num in self.cfg.priority_map.items():
            if num == pid:
                return local
        return self.priority

    def _assignee_value(self) -> str | None:
        if not self.assignee:
            return None
        return f"[[{self.assignee}]]" if self.cfg.layout.assignee_links else self.assignee

    def _link_contents(self, links: list[tuple[str, str]], item: str) -> str | None:
        parts = []
        for kind, target in links:
            try:
                if kind == "note":
                    path = self._find_note(target)
                    if path is None:
                        self.plan.warnings.append(f'"{item}": linked note [[{target}]] not found')
                        continue
                    parts.append(normalize_md(_strip_frontmatter(path.read_text(encoding="utf-8"))))
                else:
                    parts.append(normalize_md(self.fetch(target)))
            except Exception as e:  # a dead link shouldn't stop the outline
                self.plan.warnings.append(f'"{item}": could not read {target}: {e}')
        parts = [p for p in parts if p]
        return "\n\n---\n\n".join(parts) if parts else None

    def _find_note(self, target: str) -> Path | None:
        name = target if target.lower().endswith(".md") else f"{target}.md"
        local = self.base_dir / name
        if local.is_file():
            return local
        rels = self.index.by_stem.get(Path(name).stem.casefold(), [])
        return self.root / rels[0] if rels else None

    # --------------------------------------------------------------- lists
    def _list_dir(self, name: str) -> tuple[str, bool]:
        """Existing list folder (live or archived) with this name, or a new one's path."""
        arch = self.cfg.layout.archive_dir
        for parent in (self.space_dir, self.space_dir / arch):
            if not parent.is_dir():
                continue
            for d in sorted(parent.iterdir()):
                if not d.is_dir() or is_ignored_name(d.name):
                    continue
                fn = d / f"{d.name}.md"
                title = note_title(Note.load(fn)) if fn.is_file() else d.name
                if name.casefold() in (title.casefold(), d.name.casefold()):
                    return d.relative_to(self.root).as_posix(), False
        stem = sanitize(name)
        n = 2
        while name_taken(self.space_dir, stem):
            stem = f"{sanitize(name)} ({n})"
            n += 1
        return (self.space_dir / stem).relative_to(self.root).as_posix(), True

    def apply(self, items: list[Item]) -> Plan:
        if not self.space_dir.is_dir():
            raise SystemExit(f"{self.space_dir} does not exist: --into must name a synced space's folder")
        for top in items:
            name, links = split_links(top.text)
            rel, new = self._list_dir(name)
            fn = f"{rel}/{Path(rel).name}.md"
            if new or not (self.root / fn).exists():
                note = Note.new(Path(fn))
                if self.cfg.layout.list_type:
                    note.set("type", self.cfg.layout.list_type)
                if Path(rel).name != name:
                    note.set("aliases", [name])
                desc = self._link_contents(links, name)
                note.body = desc + "\n" if desc else ""
                if not self.dry_run:
                    (self.root / rel).mkdir(parents=True, exist_ok=True)
                self._write(note, fn, new=True)
                self.plan.created.append(f"list {name}")
            else:
                self.plan.unchanged += 1
            list_name = name
            for child in top.children:
                self._task(child, rel, list_name, parent_stem=None)
        return self.plan

    # --------------------------------------------------------------- tasks
    def _existing_task(self, list_rel: str, name: str) -> str | None:
        prefix = list_rel + "/"
        skip = {self.cfg.layout.attachments_dir, self.cfg.layout.docs_dir}
        own = {f"{list_rel}/{Path(list_rel).name}.md", f"{list_rel}/{self.cfg.layout.list_index_file}"}
        for rel in self.index.notes:
            if not rel.startswith(prefix) or rel in own:
                continue
            if any(part in skip for part in Path(rel[len(prefix):]).parts[:-1]):
                continue
            n = self.index.note(rel)
            if n is not None and note_title(n).casefold() == name.casefold():
                return rel
        return None

    def _task(self, item: Item, list_rel: str, list_name: str, parent_stem: str | None) -> None:
        name, links = split_links(item.text)
        if not name:
            self.plan.warnings.append(f"skipped a bullet with no text: {item.text!r}")
            return
        desc = self._link_contents(links, name) if links else None
        rel = self._existing_task(list_rel, name)
        priority = self._local_priority()
        assignee = self._assignee_value()
        if rel is None:
            stem = sanitize(name)
            if self.index.stem_taken(stem):
                stem = sanitize(f"{name} ({list_name})")
            n = 2
            while self.index.stem_taken(stem):
                stem = sanitize(f"{name} ({list_name} {n})")
                n += 1
            rel = f"{list_rel}/{stem}.md"
            note = Note.new(Path(rel))
            if self.cfg.layout.task_type:
                note.set("type", self.cfg.layout.task_type)
            if self.status:
                note.set("status", self.status)
            if priority:
                note.set("priority", priority)
            if assignee:
                note.set("assignees", [assignee])
            if parent_stem:
                note.set("parent", f"[[{parent_stem}]]")
            if stem != name:
                note.set("aliases", [name])
            note.body = render_body(desc or "", [])
            self._write(note, rel, new=True)
            self.plan.created.append(rel)
        else:
            note = self.index.note(rel)
            changed = []
            if priority and str(note.get("priority") or "") != priority:
                note.set("priority", priority)
                changed.append("priority")
            if assignee:
                cur = note.get("assignees") or []
                cur = cur if isinstance(cur, list) else [cur]
                if not any(str(a).strip("[]").casefold() == self.assignee.casefold() for a in cur):
                    note.set("assignees", list(cur) + [assignee])
                    changed.append("assignees")
            want_parent = f"[[{parent_stem}]]" if parent_stem else None
            if want_parent and note.get("parent") != want_parent:
                note.set("parent", want_parent)
                changed.append("parent")
            if desc is not None:
                body = parse_body(note.body, {self.cfg.layout.checklist_heading})
                if body.description != normalize_md(desc):
                    note.body = render_body(desc, body.checklists, body.conflicts)
                    changed.append("description")
            if changed:
                self._write(note, rel, new=False)
                self.plan.updated.append(f"{rel} ({', '.join(changed)})")
            else:
                self.plan.unchanged += 1
        stem = Path(rel).stem
        for child in item.children:
            self._task(child, list_rel, list_name, parent_stem=stem)


def run_outline(cfg: Config, path: str, into: str, *, priority=None, assignee=None, status=None, fetch=fetch_url) -> Plan:
    if path == "-":
        import sys

        text, base = sys.stdin.read(), Path(cfg.vault_path)
    else:
        p = Path(path)
        text, base = p.read_text(encoding="utf-8"), p.parent
    w = OutlineWriter(cfg, into, base_dir=base, priority=priority, assignee=assignee, status=status, fetch=fetch)
    return w.apply(parse_outline(text))


__all__ = ["parse_outline", "split_links", "run_outline", "OutlineWriter"]
