"""File-name sanitizing, wikilink parsing and link rewriting."""

from __future__ import annotations

import re
import unicodedata

BAD_CHARS = re.compile(r'[/\\:#^\[\]|<>"?*\x00-\x1f]')
WIKILINK = re.compile(r"\[\[([^\[\]|#^]+)((?:#[^\[\]|]*)?(?:\^[^\[\]|]*)?)(\|[^\[\]]*)?\]\]")
CLICKUP_TASK_URL = re.compile(r"https?://app\.clickup\.com/t/(?:\d+/)?([A-Za-z0-9_-]+)")
MAX_NAME = 120


def sanitize(name: str) -> str:
    s = unicodedata.normalize("NFC", name)
    s = s.replace("/", " - ").replace("\\", " - ")
    s = BAD_CHARS.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip().strip(".").strip()
    if len(s) > MAX_NAME:
        s = s[:MAX_NAME].rstrip()
    return s or "Untitled"


def needs_alias(name: str) -> bool:
    return sanitize(name) != name


def parse_link(value: object) -> tuple[str, str] | None:
    """Return ("name", target) for [[target]] or ("id", task_id) for a ClickUp URL / clickup:<id>."""
    if value is None:
        return None
    s = str(value).strip()
    m = WIKILINK.search(s)
    if m:
        target = m.group(1).strip()
        target = target.rsplit("/", 1)[-1]
        if target.lower().endswith(".md"):
            target = target[:-3]
        return ("name", target)
    m = CLICKUP_TASK_URL.search(s)
    if m:
        return ("id", m.group(1))
    if s.startswith("clickup:"):
        return ("id", s[len("clickup:"):])
    return None


def wikilink(name: str) -> str:
    return f"[[{name}]]"


def rewrite_links(text: str, old: str, new: str) -> str:
    """Rewrite [[old]], [[old|alias]], [[old#heading]], [[path/old]] to point at new."""

    def repl(m: re.Match) -> str:
        target = m.group(1)
        base = target.rsplit("/", 1)[-1]
        stem = base[:-3] if base.lower().endswith(".md") else base
        if stem.strip() != old:
            return m.group(0)
        prefix = target[: len(target) - len(base)]
        ext = ".md" if base.lower().endswith(".md") else ""
        return f"[[{prefix}{new}{ext}{m.group(2) or ''}{m.group(3) or ''}]]"

    return WIKILINK.sub(repl, text)
