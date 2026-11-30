"""Split a task note body into description, checklists and sync-conflict blocks, and render it back."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CHECK_RE = re.compile(r"^(\s*)[-*+] \[([ xX])\] ?(.*)$")
HEADING_RE = re.compile(r"^## +(.+?)\s*#*\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
CONFLICT_START = re.compile(r"^> \[!warning\][-+]? Sync conflict", re.I)


@dataclass
class ChecklistItem:
    name: str
    resolved: bool = False
    children: list["ChecklistItem"] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"name": self.name, "resolved": self.resolved, "children": [c.to_dict() for c in self.children]}

    @classmethod
    def from_dict(cls, d: dict) -> "ChecklistItem":
        return cls(d["name"], bool(d.get("resolved")), [cls.from_dict(c) for c in d.get("children", [])])


@dataclass
class Checklist:
    name: str
    items: list[ChecklistItem] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"name": self.name, "items": [i.to_dict() for i in self.items]}

    @classmethod
    def from_dict(cls, d: dict) -> "Checklist":
        return cls(d["name"], [ChecklistItem.from_dict(i) for i in d.get("items", [])])


@dataclass
class Body:
    description: str
    checklists: list[Checklist]
    conflicts: list[str]  # raw conflict callout blocks, kept verbatim


def _is_checklist_section(lines: list[str]) -> bool:
    content = [l for l in lines if l.strip()]
    return bool(content) and all(CHECK_RE.match(l) for l in content)


def _parse_items(lines: list[str]) -> list[ChecklistItem]:
    roots: list[ChecklistItem] = []
    stack: list[tuple[int, ChecklistItem]] = []
    for line in lines:
        m = CHECK_RE.match(line)
        if not m:
            continue
        indent = len(m.group(1).replace("\t", "    "))
        item = ChecklistItem(m.group(3).rstrip(), m.group(2) in "xX")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stack:
            stack[-1][1].children.append(item)
        else:
            roots.append(item)
        stack.append((indent, item))
    return roots


def parse_body(text: str, checklist_names: set[str]) -> Body:
    """checklist_names: headings (casefolded) that may hold checklists."""
    names = {n.casefold() for n in checklist_names}
    lines = text.replace("\r\n", "\n").split("\n")
    # 1. split out conflict callouts
    kept: list[str] = []
    conflicts: list[str] = []
    i = 0
    in_fence = False
    while i < len(lines):
        line = lines[i]
        if FENCE_RE.match(line):
            in_fence = not in_fence
        if not in_fence and CONFLICT_START.match(line):
            j = i
            while j < len(lines) and lines[j].startswith(">"):
                j += 1
            conflicts.append("\n".join(lines[i:j]))
            i = j
            continue
        kept.append(line)
        i += 1
    # 2. find level-2 sections
    sections: list[tuple[int, int, str]] = []  # (start, end, heading)
    in_fence = False
    heads: list[tuple[int, str]] = []
    for idx, line in enumerate(kept):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = HEADING_RE.match(line)
        if m:
            heads.append((idx, m.group(1)))
        elif line.startswith("# "):
            heads.append((idx, "\0h1"))
    for n, (idx, h) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(kept)
        sections.append((idx, end, h))
    checklists: list[Checklist] = []
    remove: list[tuple[int, int]] = []
    for start, end, h in sections:
        if h.casefold() in names and _is_checklist_section(kept[start + 1: end]):
            checklists.append(Checklist(h, _parse_items(kept[start + 1: end])))
            remove.append((start, end))
    desc_lines = [l for idx, l in enumerate(kept) if not any(s <= idx < e for s, e in remove)]
    return Body(normalize_md("\n".join(desc_lines)), checklists, conflicts)


def normalize_md(s: str) -> str:
    s = s.replace("\r\n", "\n")
    s = "\n".join(l.rstrip() for l in s.split("\n"))
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip("\n")


def render_items(items: list[ChecklistItem], depth: int = 0) -> list[str]:
    out = []
    for it in items:
        out.append(f"{'  ' * depth}- [{'x' if it.resolved else ' '}] {it.name}".rstrip())
        out.extend(render_items(it.children, depth + 1))
    return out


def render_body(description: str, checklists: list[Checklist], conflicts: list[str] = ()) -> str:
    parts = []
    if description.strip():
        parts.append(description.strip("\n"))
    for cl in checklists:
        parts.append(f"## {cl.name}\n" + "\n".join(render_items(cl.items)))
    for c in conflicts:
        parts.append(c)
    return ("\n\n".join(parts) + "\n") if parts else ""


def checklists_to_canon(cls: list[Checklist]) -> list[dict]:
    return [c.to_dict() for c in cls]
