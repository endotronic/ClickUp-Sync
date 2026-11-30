"""Markdown note with YAML frontmatter, edited surgically.

Only the frontmatter keys we change are re-rendered; every other byte of the file is kept as-is
(key order, comments, quoting, blank lines, body, trailing newline, line endings).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

_yaml = YAML(typ="safe", pure=True)

_TOP_KEY = re.compile(r"^([^\s#\-][^:]*?):(\s|$)")


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


@dataclass
class Note:
    path: Path
    fm_lines: list[str] = field(default_factory=list)  # lines between the --- fences, without newlines
    body: str = ""  # everything after the closing fence (\n line endings)
    has_fm: bool = False
    crlf: bool = False
    fm: dict = field(default_factory=dict)
    fm_error: str | None = None
    raw_hash: str = ""

    # ---------------------------------------------------------------- parse
    @classmethod
    def parse(cls, text: str, path: Path | str = "") -> "Note":
        n = cls(path=Path(path))
        n.raw_hash = file_hash(text.encode())
        n.crlf = "\r\n" in text
        text = text.replace("\r\n", "\n")
        if text.startswith("---\n") or text == "---":
            rest = text[4:]
            m = re.search(r"^(---|\.\.\.)[ \t]*$", rest, re.M)
            if m:
                fm_text = rest[: m.start()]
                after = rest[m.end():]
                if after.startswith("\n"):
                    after = after[1:]
                n.has_fm = True
                n.fm_lines = fm_text.split("\n")
                if n.fm_lines and n.fm_lines[-1] == "":
                    n.fm_lines.pop()
                n.body = after
                try:
                    loaded = _yaml.load(fm_text) if fm_text.strip() else {}
                    n.fm = loaded if isinstance(loaded, dict) else {}
                except YAMLError as e:
                    n.fm_error = str(e)
                    n.fm = {}
                return n
        n.body = text
        return n

    @classmethod
    def load(cls, path: Path) -> "Note":
        return cls.parse(path.read_text(encoding="utf-8"), path)

    @classmethod
    def new(cls, path: Path, props: dict[str, Any] | None = None, body: str = "") -> "Note":
        n = cls(path=Path(path), has_fm=True, body=body)
        for k, v in (props or {}).items():
            n.set(k, v)
        return n

    # ------------------------------------------------------------ accessors
    def get(self, key: str, default: Any = None) -> Any:
        v = self.fm.get(key, default)
        return v

    def __contains__(self, key: str) -> bool:
        return key in self.fm

    def _key_span(self, key: str) -> tuple[int, int] | None:
        """Line range [start, end) of a top-level key and its continuation lines."""
        start = None
        for i, line in enumerate(self.fm_lines):
            m = _TOP_KEY.match(line)
            if m and _unquote_key(m.group(1)) == key:
                start = i
                break
        if start is None:
            return None
        end = start + 1
        while end < len(self.fm_lines):
            line = self.fm_lines[end]
            if line.startswith((" ", "\t", "- ")) or line == "-":
                end += 1
                continue
            if line.strip() == "":
                # blank line: part of the value only if an indented line follows
                j = end
                while j < len(self.fm_lines) and self.fm_lines[j].strip() == "":
                    j += 1
                if j < len(self.fm_lines) and self.fm_lines[j].startswith((" ", "\t", "- ")):
                    end = j
                    continue
            break
        return start, end

    def set(self, key: str, value: Any, *, flow: bool | None = None) -> bool:
        """Set a top-level key. Returns True if the file content changed."""
        if self.fm_error:
            raise ValueError(f"{self.path}: refusing to edit unparseable frontmatter: {self.fm_error}")
        span = self._key_span(key)
        if flow is None and span is not None:
            first = self.fm_lines[span[0]]
            after_colon = first.split(":", 1)[1].strip()
            flow = after_colon.startswith("[")
        if span is not None and _same(self.fm.get(key), value):
            return False
        lines = render_kv(key, value, flow=bool(flow))
        if span is None:
            self.fm_lines.extend(lines)
        else:
            self.fm_lines[span[0]: span[1]] = lines
        self.fm[key] = value
        self.has_fm = True
        return True

    def delete(self, key: str) -> bool:
        span = self._key_span(key)
        if span is None:
            return False
        del self.fm_lines[span[0]: span[1]]
        self.fm.pop(key, None)
        return True

    # --------------------------------------------------------------- output
    def render(self) -> str:
        if self.has_fm:
            fm = "\n".join(self.fm_lines)
            text = "---\n" + (fm + "\n" if self.fm_lines else "") + "---\n" + self.body
        else:
            text = self.body
        if self.crlf:
            text = text.replace("\n", "\r\n")
        return text

    def write(self, path: Path | None = None) -> str:
        """Atomically write the note. Returns the new file hash."""
        path = Path(path or self.path)
        data = self.render().encode("utf-8")
        atomic_write(path, data)
        self.path = path
        self.raw_hash = file_hash(data)
        return self.raw_hash


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if path.exists():
            try:
                os.chmod(tmp, path.stat().st_mode & 0o777)
            except OSError:
                pass
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------ rendering
_PLAIN_OK = re.compile(r"^[A-Za-z0-9_./()'+@~$%^&*=<>?!,;:\- \u00a0-\uffff]+$")
_RESERVED = re.compile(
    r"^(true|false|yes|no|on|off|null|~|y|n|[-+]?(\d[\d_]*)?(\.\d+)?([eE][-+]?\d+)?|0x[0-9a-fA-F]+|0o[0-7]+|\.inf|\.nan|\d{4}-\d\d?-\d\d?.*|\d+:\d+.*)$",
    re.I,
)


def render_scalar(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%dT%H:%M")
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v)
    if isinstance(v, DateStr):
        return s
    if (
        s
        and s == s.strip()
        and _PLAIN_OK.match(s)
        and not _RESERVED.match(s)
        and s[0] not in "-?:,[]{}#&*!|>'\"%@`"
        and ": " not in s
        and not s.endswith(":")
        and " #" not in s
    ):
        return s
    return _dq(s)


def _dq(s: str) -> str:
    out = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{out}"'


class DateStr(str):
    """A string that should be rendered unquoted (a YAML date like 2026-12-15)."""


def render_kv(key: str, value: Any, *, flow: bool = False) -> list[str]:
    k = key if re.match(r"^[A-Za-z_][\w\-]*$", key) else _dq(key)
    if isinstance(value, (list, tuple)):
        if not value:
            return [f"{k}: []"]
        if flow:
            return [f"{k}: [" + ", ".join(render_scalar(x) for x in value) + "]"]
        return [f"{k}:"] + [f"  - {render_scalar(x)}" for x in value]
    if isinstance(value, dict):
        lines = [f"{k}:"]
        for kk, vv in value.items():
            for line in render_kv(str(kk), vv):
                lines.append("  " + line)
        return lines
    sv = render_scalar(value)
    return [f"{k}: {sv}" if sv != "" else f"{k}:"]


def _unquote_key(k: str) -> str:
    k = k.strip()
    if len(k) >= 2 and k[0] == k[-1] and k[0] in "'\"":
        return k[1:-1]
    return k


def _norm_for_cmp(v: Any) -> Any:
    if isinstance(v, (dt.date, dt.datetime)):
        return render_scalar(v)
    if isinstance(v, (list, tuple)):
        return [_norm_for_cmp(x) for x in v]
    if isinstance(v, DateStr):
        return str(v)
    return v


def _same(a: Any, b: Any) -> bool:
    na, nb = _norm_for_cmp(a), _norm_for_cmp(b)
    return na == nb and type(na) is type(nb)
