"""Thin ClickUp REST client (v2 + v3) with rate limiting and dry-run support."""

from __future__ import annotations

import itertools
import logging
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import httpx

log = logging.getLogger(__name__)

BASE = "https://api.clickup.com/api"
WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


class ClickUpError(Exception):
    def __init__(self, status: int, body: Any, method: str, path: str):
        self.status = status
        self.body = body
        super().__init__(f"{method} {path} -> {status}: {body}")


class ClickUpClient:
    def __init__(
        self,
        token: str,
        *,
        dry_run: bool = False,
        base_url: str = BASE,
        transport: httpx.BaseTransport | None = None,
        min_remaining: int = 3,
        timeout: float = 30.0,
    ):
        self.dry_run = dry_run
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": token},
            timeout=timeout,
            transport=transport,
        )
        self._lock = threading.Lock()
        self._remaining: int | None = None
        self._reset_at: float = 0.0
        self._min_remaining = min_remaining
        self._fake_ids = itertools.count(1)
        self.last_success: float = 0.0
        self.request_count = 0

    # ------------------------------------------------------------------ core
    def _throttle(self) -> None:
        if self._remaining is not None and self._remaining <= self._min_remaining:
            wait = self._reset_at - time.time() + 0.5
            if wait > 0:
                log.info("rate limit nearly exhausted; sleeping %.1fs", wait)
                time.sleep(min(wait, 65))
            self._remaining = None

    def _note_headers(self, r: httpx.Response) -> None:
        rem = r.headers.get("x-ratelimit-remaining")
        reset = r.headers.get("x-ratelimit-reset")
        if rem is not None:
            try:
                self._remaining = int(rem)
            except ValueError:
                pass
        if reset is not None:
            try:
                self._reset_at = float(reset)
            except ValueError:
                pass

    def request(
        self,
        method: str,
        path: str,
        *,
        version: int = 2,
        params: dict | None = None,
        json: Any = None,
        files: Any = None,
        data: Any = None,
        fake: Any = None,
    ) -> Any:
        method = method.upper()
        url = f"/v{version}/{path.lstrip('/')}"
        if self.dry_run and method in WRITE_METHODS:
            log.info("DRY-RUN would %s %s %s", method, url, _short(json if json is not None else data))
            if fake is not None:
                return fake
            return {"id": f"dryrun-{next(self._fake_ids)}"}
        attempt = 0
        while True:
            with self._lock:
                self._throttle()
                try:
                    r = self._http.request(method, url, params=params, json=json, files=files, data=data)
                except httpx.TransportError as e:
                    attempt += 1
                    if attempt > 5:
                        raise
                    log.warning("transport error %s on %s %s; retrying", e, method, url)
                    time.sleep(min(2**attempt, 30))
                    continue
                self.request_count += 1
                self._note_headers(r)
            if r.status_code == 429:
                attempt += 1
                wait = max(self._reset_at - time.time(), 0) + 1 if self._reset_at else 2**attempt
                log.warning("429 rate limited on %s %s; waiting %.1fs", method, url, wait)
                time.sleep(min(wait, 65))
                continue
            if r.status_code >= 500 and attempt < 4:
                attempt += 1
                log.warning("%s on %s %s; retrying", r.status_code, method, url)
                time.sleep(2**attempt)
                continue
            if r.status_code >= 400:
                try:
                    body = r.json()
                except Exception:
                    body = r.text
                raise ClickUpError(r.status_code, body, method, url)
            self.last_success = time.time()
            if not r.content:
                return {}
            ctype = r.headers.get("content-type", "")
            if "json" in ctype:
                return r.json()
            return r.content

    def get(self, path: str, **kw) -> Any:
        return self.request("GET", path, **kw)

    def download(self, url: str, dest: Path) -> None:
        """Download an attachment URL (absolute) to dest, atomically."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.part")
        with self._lock:
            self._throttle()
        with self._http.stream("GET", url) as r:
            if r.status_code >= 400:
                raise ClickUpError(r.status_code, r.read()[:200], "GET", url)
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
        tmp.replace(dest)

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------- hierarchy
    def user(self) -> dict:
        return self.get("user")["user"]

    def teams(self) -> list[dict]:
        return self.get("team")["teams"]

    def spaces(self, team_id: str, archived: bool = False) -> list[dict]:
        return self.get(f"team/{team_id}/space", params={"archived": str(archived).lower()})["spaces"]

    def space(self, space_id: str) -> dict:
        return self.get(f"space/{space_id}")

    def folders(self, space_id: str, archived: bool = False) -> list[dict]:
        return self.get(f"space/{space_id}/folder", params={"archived": str(archived).lower()})["folders"]

    def folderless_lists(self, space_id: str, archived: bool = False) -> list[dict]:
        return self.get(f"space/{space_id}/list", params={"archived": str(archived).lower()})["lists"]

    def folder_lists(self, folder_id: str, archived: bool = False) -> list[dict]:
        return self.get(f"folder/{folder_id}/list", params={"archived": str(archived).lower()})["lists"]

    def list(self, list_id: str) -> dict:
        return self.get(f"list/{list_id}")

    # ----------------------------------------------------------------- tasks
    def iter_list_tasks(self, list_id: str, *, updated_gt: int | None = None, archived: bool = False) -> Iterator[dict]:
        page = 0
        while True:
            params: dict[str, Any] = {
                "page": page,
                "include_closed": "true",
                "subtasks": "true",
                "include_markdown_description": "true",
                "archived": str(archived).lower(),
            }
            if updated_gt is not None:
                params["date_updated_gt"] = updated_gt
            d = self.get(f"list/{list_id}/task", params=params)
            tasks = d.get("tasks", [])
            yield from tasks
            if d.get("last_page", True) or not tasks:
                return
            page += 1

    def iter_team_tasks(self, team_id: str, *, updated_gt: int | None = None, space_ids: list[str] | None = None, archived: bool = False) -> Iterator[dict]:
        page = 0
        while True:
            params: list[tuple[str, Any]] = [
                ("page", page),
                ("include_closed", "true"),
                ("subtasks", "true"),
                ("include_markdown_description", "true"),
                ("order_by", "updated"),
                ("archived", str(archived).lower()),
            ]
            if updated_gt is not None:
                params.append(("date_updated_gt", updated_gt))
            for s in space_ids or []:
                params.append(("space_ids[]", s))
            d = self.get(f"team/{team_id}/task", params=params)
            tasks = d.get("tasks", [])
            yield from tasks
            if d.get("last_page", True) or not tasks:
                return
            page += 1

    def task(self, task_id: str) -> dict:
        return self.get(f"task/{task_id}", params={"include_markdown_description": "true", "include_subtasks": "true"})

    def members(self, team_id: str) -> list[dict]:
        for t in self.teams():
            if str(t["id"]) == str(team_id):
                return [m["user"] for m in t.get("members", [])]
        return []

    # ------------------------------------------------------------------ docs
    def iter_docs(self, workspace_id: str, archived: bool = False) -> Iterator[dict]:
        cursor = None
        while True:
            params: dict[str, Any] = {"limit": 100}
            if archived:
                params["archived"] = "true"  # the listing omits archived docs unless asked
            if cursor:
                params["next_cursor"] = cursor
            d = self.get(f"workspaces/{workspace_id}/docs", version=3, params=params)
            yield from d.get("docs", [])
            cursor = d.get("next_cursor")
            if not cursor:
                return

    def doc_pages(self, workspace_id: str, doc_id: str) -> list[dict]:
        return self.get(
            f"workspaces/{workspace_id}/docs/{doc_id}/pages",
            version=3,
            params={"max_page_depth": -1, "content_format": "text/md"},
        )


def _short(v: Any, n: int = 300) -> str:
    s = repr(v)
    return s if len(s) <= n else s[:n] + "…"
