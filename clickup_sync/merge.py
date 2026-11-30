"""Field-level three-way merge.

The base for each field stores both the local and the remote canonical value as of the last sync
({"l": ..., "r": ...}). A side has changed when its current value differs from its own base. This
absorbs lossy round-trips (e.g. Markdown that ClickUp re-renders differently) without needing a
perfect normalizer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .mapping import MERGE_FIELDS, SET_FIELDS

Winner = Literal["local", "remote"]


@dataclass
class Conflict:
    field: str
    local: Any
    remote: Any
    kept: Winner


@dataclass
class MergeResult:
    push: dict = field(default_factory=dict)  # field -> value to send to ClickUp
    pull: dict = field(default_factory=dict)  # field -> value to write to the note
    conflicts: list[Conflict] = field(default_factory=list)
    body_conflict: str | None = None  # remote description that lost to the local one
    merged: dict = field(default_factory=dict)  # field -> final value (what both sides should hold)


def merge_sets(base: list, local: list, remote: list) -> list:
    b, l, r = set(base or []), set(local or []), set(remote or [])
    return sorted((b | (l - b) | (r - b)) - (b - l) - (b - r))


def _flatten(checklists: list[dict]) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}

    def walk(cl: str, items: list[dict], path: tuple):
        for i, it in enumerate(items):
            p = path + (it["name"],)
            out[(cl,) + p] = {"resolved": it["resolved"], "order": len(out)}
            walk(cl, it.get("children") or [], p)

    for c in checklists or []:
        out[(c["name"],)] = {"resolved": None, "order": len(out)}
        walk(c["name"], c.get("items") or [], ())
    return out


def _unflatten(flat: dict[tuple, dict]) -> list[dict]:
    keys = sorted(flat, key=lambda k: flat[k]["order"])
    checklists: list[dict] = []
    nodes: dict[tuple, dict] = {}
    for k in keys:
        if len(k) == 1:
            node = {"name": k[0], "items": []}
            checklists.append(node)
            nodes[k] = node
            continue
        parent_key = k[:-1]
        parent = nodes.get(parent_key)
        if parent is None:
            continue  # orphan: parent removed
        item = {"name": k[-1], "resolved": bool(flat[k]["resolved"]), "children": []}
        (parent["items"] if len(parent_key) == 1 else parent["children"]).append(item)
        nodes[k] = item
    return checklists


def merge_checklists(base: list, local: list, remote: list) -> list:
    """Merge checklists as sets of items keyed by (checklist, item path)."""
    b, l, r = _flatten(base), _flatten(local), _flatten(remote)
    out: dict[tuple, dict] = {}
    order = 0
    # remote order first, then local additions
    for src in (r, l):
        for k in sorted(src, key=lambda k: src[k]["order"]):
            if k in out:
                continue
            in_b, in_l, in_r = k in b, k in l, k in r
            if in_b and (not in_l or not in_r):
                continue  # deleted on one side
            if not in_b and not (in_l or in_r):
                continue
            rb = b[k]["resolved"] if in_b else None
            rl = l[k]["resolved"] if in_l else rb
            rr = r[k]["resolved"] if in_r else rb
            if rl == rr:
                res = rl
            elif rl == rb:
                res = rr
            elif rr == rb:
                res = rl
            else:
                res = bool(rl or rr)
            out[k] = {"resolved": res, "order": order}
            order += 1
    return _unflatten(out)


def merge(
    base: dict | None,
    local: dict,
    remote: dict,
    *,
    newer: Winner,
    fields: list[str] = MERGE_FIELDS,
    can_push: bool = True,
    can_pull: bool = True,
    hold_description: bool = False,
) -> MergeResult:
    """Three-way merge.

    newer: which side was modified most recently; it wins scalar conflicts under newest_wins.
    can_push/can_pull restrict direction (pull_only / push_only spaces).
    hold_description: local description is not pushed (the note has an unresolved body conflict).
    """
    res = MergeResult()
    for f in fields:
        lv, rv = local.get(f), remote.get(f)
        fb = (base or {}).get(f)
        if fb is None:
            bl = br = _MISSING
        else:
            bl, br = fb.get("l"), fb.get("r")
        lchg = bl is _MISSING or lv != bl
        rchg = br is _MISSING or rv != br
        if bl is _MISSING and lv == rv:
            res.merged[f] = rv
            continue
        if not can_push:
            lchg_eff, rchg_eff = False, True
        elif not can_pull:
            lchg_eff, rchg_eff = True, False
        else:
            lchg_eff, rchg_eff = lchg, rchg

        if f == "description" and hold_description and lchg_eff:
            # don't push while the user is resolving a conflict
            res.merged[f] = lv
            continue

        if not lchg_eff and not rchg_eff:
            res.merged[f] = rv if lv == bl else lv
            continue
        if lchg_eff and not rchg_eff:
            if lv != rv:
                res.push[f] = lv
            res.merged[f] = lv
            continue
        if rchg_eff and not lchg_eff:
            if lv != rv:
                res.pull[f] = rv
            res.merged[f] = rv
            continue
        # both changed
        if lv == rv:
            res.merged[f] = rv
            continue
        if f in SET_FIELDS and bl is not _MISSING:
            m = merge_sets(bl, lv, rv)
            if m != lv:
                res.pull[f] = m
            if m != rv:
                res.push[f] = m
            res.merged[f] = m
            continue
        if f == "checklists":
            m = merge_checklists(bl if bl is not _MISSING else [], lv or [], rv or [])
            if m != lv:
                res.pull[f] = m
            if m != rv:
                res.push[f] = m
            res.merged[f] = m
            continue
        if f == "description":
            # never auto-resolve: keep local, surface remote
            res.body_conflict = rv
            res.conflicts.append(Conflict(f, lv, rv, "local"))
            res.merged[f] = lv
            continue
        # scalar conflict
        winner = newer
        if winner == "local":
            res.push[f] = lv
            res.merged[f] = lv
        else:
            res.pull[f] = rv
            res.merged[f] = rv
        res.conflicts.append(Conflict(f, lv, rv, winner))
    return res


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


_MISSING: Any = _Missing()
