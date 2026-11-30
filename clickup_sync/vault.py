"""Scan the vault and perform (dry-run aware) filesystem writes."""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .notes.note import Note, atomic_write, file_hash

log = logging.getLogger(__name__)

IGNORED_DIR_PREFIXES = (".",)


def is_ignored_name(name: str) -> bool:
    return name.startswith(IGNORED_DIR_PREFIXES) or ".sync-conflict-" in name or name.endswith(".tmp")


def name_taken(parent: Path, name: str) -> bool:
    """Case-insensitive: two names differing only in case collide on Windows and macOS."""
    if not parent.is_dir():
        return False
    want = name.casefold()
    return any(p.name.casefold() == want for p in parent.iterdir())


@dataclass
class VaultIndex:
    root: Path
    notes: dict[str, Path] = field(default_factory=dict)  # rel path -> abs path for every .md
    by_stem: dict[str, list[str]] = field(default_factory=dict)  # casefolded stem -> rel paths
    _cache: dict[str, Note] = field(default_factory=dict)

    @classmethod
    def scan(cls, root: Path) -> "VaultIndex":
        idx = cls(root=root)
        if not root.exists():
            return idx
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not is_ignored_name(d))
            for fn in sorted(filenames):
                if is_ignored_name(fn):
                    if ".sync-conflict-" in fn:
                        log.warning("ignoring sync-conflict file %s", Path(dirpath, fn))
                    continue
                if not fn.endswith(".md"):
                    continue
                p = Path(dirpath, fn)
                rel = p.relative_to(root).as_posix()
                idx.add(rel)
        return idx

    def add(self, rel: str) -> None:
        self.notes[rel] = self.root / rel
        stem = Path(rel).stem.casefold()
        lst = self.by_stem.setdefault(stem, [])
        if rel not in lst:
            lst.append(rel)

    def remove(self, rel: str) -> None:
        self.notes.pop(rel, None)
        self._cache.pop(rel, None)
        stem = Path(rel).stem.casefold()
        if stem in self.by_stem:
            self.by_stem[stem] = [r for r in self.by_stem[stem] if r != rel]
            if not self.by_stem[stem]:
                del self.by_stem[stem]

    def note(self, rel: str) -> Note | None:
        if rel in self._cache:
            return self._cache[rel]
        p = self.root / rel
        try:
            n = Note.load(p)
        except (OSError, UnicodeDecodeError) as e:
            log.warning("cannot read %s: %s", p, e)
            return None
        n.path = Path(rel)
        self._cache[rel] = n
        return n

    def forget(self, rel: str) -> None:
        self._cache.pop(rel, None)

    def stem_taken(self, stem: str, except_rel: str | None = None) -> bool:
        return any(r != except_rel for r in self.by_stem.get(stem.casefold(), []))


class VaultWriter:
    """All filesystem mutations go through here so dry-run is honoured everywhere."""

    def __init__(self, root: Path, dry_run: bool):
        self.root = root
        self.dry_run = dry_run

    def write_note(self, note: Note, rel: str, reason: str = "") -> str:
        data = note.render().encode("utf-8")
        if self.dry_run:
            log.info("DRY-RUN would write %s %s", rel, reason)
            return file_hash(data)
        atomic_write(self.root / rel, data)
        log.debug("wrote %s %s", rel, reason)
        return file_hash(data)

    def mkdir(self, rel: str) -> None:
        if self.dry_run:
            if not (self.root / rel).exists():
                log.info("DRY-RUN would mkdir %s", rel)
            return
        (self.root / rel).mkdir(parents=True, exist_ok=True)

    def move(self, src: str, dst: str) -> None:
        if self.dry_run:
            log.info("DRY-RUN would move %s -> %s", src, dst)
            return
        d = self.root / dst
        d.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.root / src, d)
        # remove now-empty parent dirs of src (e.g. attachment folders)
        try:
            (self.root / src).parent.rmdir()
        except OSError:
            pass

    def write_bytes(self, rel: str, data: bytes) -> None:
        if self.dry_run:
            log.info("DRY-RUN would write %s (%d bytes)", rel, len(data))
            return
        atomic_write(self.root / rel, data)

    def delete(self, rel: str) -> None:
        if self.dry_run:
            log.info("DRY-RUN would delete %s", rel)
            return
        (self.root / rel).unlink(missing_ok=True)

    def rmdir(self, rel: str) -> None:
        """Remove a directory if it is empty."""
        if self.dry_run or not rel or rel == ".":
            return
        try:
            (self.root / rel).rmdir()
        except OSError:
            pass

    def trash(self, rel: str, trash_dir: str = ".clickup-sync/trash") -> str:
        dst = f"{trash_dir}/{rel}"
        n = 1
        while (self.root / dst).exists():
            p = Path(rel)
            dst = f"{trash_dir}/{p.parent.as_posix()}/{p.stem} ({n}){p.suffix}"
            n += 1
        if self.dry_run:
            log.info("DRY-RUN would move %s to trash", rel)
            return dst
        self.move(rel, dst)
        return dst

    def rmtree_if_empty(self, rel: str) -> None:
        if self.dry_run:
            return
        p = self.root / rel
        try:
            p.rmdir()
        except OSError:
            pass


def copy_tree_backup(root: Path, dest: Path) -> None:
    shutil.copytree(root, dest, dirs_exist_ok=True)
