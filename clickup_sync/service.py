"""Long-running service: vault watcher, ClickUp poller, webhooks, and a small HTTP API."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .api.client import ClickUpClient, ClickUpError
from .config import Config
from .vault import is_ignored_name

if TYPE_CHECKING:
    from .engine import Engine, RemoteTree

log = logging.getLogger("clickup_sync")

WEBHOOK_EVENTS = [
    "taskCreated", "taskUpdated", "taskDeleted", "taskPriorityUpdated", "taskStatusUpdated",
    "taskAssigneeUpdated", "taskDueDateUpdated", "taskTagUpdated", "taskMoved",
    "listCreated", "listUpdated", "listDeleted", "folderCreated", "folderUpdated", "folderDeleted",
    "spaceCreated", "spaceUpdated", "spaceDeleted",
]


class Service:
    def __init__(self, cfg: Config, client: ClickUpClient, engine: "Engine"):
        self.cfg = cfg
        self.client = client
        self.engine = engine
        self.q: queue.Queue = queue.Queue()
        self.tree: "RemoteTree | None" = None
        self.last_full = 0.0
        self.last_poll = 0.0
        self.started = time.time()
        self.stop = threading.Event()
        self.webhook_secret: str | None = None
        self.webhook_id: str | None = None
        self.webhook_deliveries = 0
        self.webhook_last: float = 0.0
        self.pass_count = 0

    # --------------------------------------------------------------- events
    def notify_local(self, path: str) -> None:
        self.q.put(("local", path))

    def notify_remote(self, task_id: str | None) -> None:
        self.q.put(("remote", task_id))

    def request_full(self) -> None:
        self.q.put(("full", None))

    # --------------------------------------------------------------- worker
    def _incremental_tree(self, task_ids: set[str]) -> "RemoteTree":
        from .engine import RemoteTree

        tree = self.tree
        assert tree is not None
        hwm = self.engine.db.kv_get("remote_hwm", 0)
        space_ids = list(tree.spaces)
        newest = hwm
        for archived in (False, True) if self.cfg.layout.include_archived else (False,):
            for t in self.client.iter_team_tasks(self.engine.team, updated_gt=hwm - 1000 if hwm else None, space_ids=space_ids, archived=archived):
                tree.tasks[t["id"]] = t
                newest = max(newest, int(t.get("date_updated") or 0))
        for tid in task_ids:
            if not tid:
                continue
            try:
                t = self.client.task(tid)
                tree.tasks[tid] = t
                newest = max(newest, int(t.get("date_updated") or 0))
            except ClickUpError as e:
                if e.status == 404:
                    tree.tasks.pop(tid, None)
                else:
                    raise
        self.engine.db.kv_set("remote_hwm", newest)
        return tree

    def _full(self) -> None:
        try:
            self.setup_webhook()  # re-register if ClickUp suspended it or the state was lost
        except ClickUpError as e:
            log.error("webhook check failed: %s", e)
        tree = self.engine.fetch_tree()
        newest = max([int(t.get("date_updated") or 0) for t in tree.tasks.values()] or [0])
        self.engine.db.kv_set("remote_hwm", max(newest, self.engine.db.kv_get("remote_hwm", 0)))
        self.tree = tree
        self.engine.run_pass(tree=tree, docs=True)
        self.last_full = self.last_poll = time.time()

    def worker(self) -> None:
        debounce = self.cfg.changes.debounce_seconds
        while not self.stop.is_set():
            now = time.time()
            full_due = now - self.last_full >= self.cfg.changes.full_scan_minutes * 60
            poll_due = now - self.last_poll >= self.cfg.changes.poll_seconds
            timeout = 1.0
            events = []
            try:
                events.append(self.q.get(timeout=timeout))
            except queue.Empty:
                pass
            # debounce: keep collecting while events keep arriving (bounded)
            if any(e[0] == "local" for e in events):
                deadline = time.time() + 30
                while time.time() < deadline:
                    try:
                        events.append(self.q.get(timeout=debounce))
                    except queue.Empty:
                        break
            else:
                while True:
                    try:
                        events.append(self.q.get_nowait())
                    except queue.Empty:
                        break
            kinds = {e[0] for e in events}
            try:
                if "full" in kinds or full_due or self.tree is None:
                    self._full()
                elif events or poll_due:
                    ids = {e[1] for e in events if e[0] == "remote" and e[1]}
                    tree = self._incremental_tree(ids)
                    self.engine.run_pass(tree=tree)
                    self.last_poll = time.time()
                else:
                    continue
                self.pass_count += 1
                self.engine.last_error = None
            except Exception as e:  # keep the service alive
                log.exception("sync pass failed")
                self.engine.last_error = f"{type(e).__name__}: {e}"
                time.sleep(10)

    # -------------------------------------------------------------- watcher
    def start_watcher(self) -> None:
        mode = self.cfg.changes.watch
        root = Path(self.cfg.vault_path)
        if mode == "off":
            return
        if mode == "inotify":
            try:
                from watchdog.events import FileSystemEventHandler
                from watchdog.observers import Observer

                svc = self

                class H(FileSystemEventHandler):
                    def on_any_event(self, event):
                        if event.event_type in ("opened", "closed_no_write"):
                            return
                        for p in (getattr(event, "src_path", ""), getattr(event, "dest_path", "")):
                            if not p:
                                continue
                            try:
                                rel = Path(p).relative_to(root)
                            except ValueError:
                                continue
                            if any(is_ignored_name(part) for part in rel.parts):
                                continue
                            svc.notify_local(rel.as_posix())

                obs = Observer()
                obs.schedule(H(), str(root), recursive=True)
                obs.daemon = True
                obs.start()
                log.info("watching %s (inotify)", root)
                return
            except Exception as e:
                log.warning("inotify watcher unavailable (%s); falling back to polling", e)

        def poll_loop():
            snap: dict[str, float] = {}
            while not self.stop.is_set():
                cur: dict[str, float] = {}
                for p in root.rglob("*"):
                    rel = p.relative_to(root)
                    if any(is_ignored_name(part) for part in rel.parts):
                        continue
                    try:
                        cur[rel.as_posix()] = p.stat().st_mtime
                    except OSError:
                        pass
                if snap and cur != snap:
                    changed = {k for k in cur.keys() | snap.keys() if cur.get(k) != snap.get(k)}
                    for k in sorted(changed)[:50]:
                        self.notify_local(k)
                snap = cur
                self.stop.wait(max(self.cfg.changes.debounce_seconds, 2))

        threading.Thread(target=poll_loop, daemon=True, name="vault-poll").start()
        log.info("watching %s (polling)", root)

    # -------------------------------------------------------------- webhooks
    def setup_webhook(self) -> None:
        """Make sure exactly one healthy ClickUp webhook points at public_url and we hold its secret.

        Runs at start and on every full scan. Webhooks for our endpoint that we can't use (unknown
        secret after a lost state DB, failing or suspended by ClickUp, or duplicates) are deleted and
        one is registered afresh. Webhooks for other endpoints are never touched.
        """
        ch = self.cfg.changes
        if not ch.webhooks_enabled or not ch.public_url or self.cfg.dry_run:
            return
        db = self.engine.db
        saved = db.kv_get("webhook") or {}
        try:
            existing = self.client.get(f"team/{self.engine.team}/webhook").get("webhooks", [])
        except ClickUpError as e:
            log.error("cannot list webhooks: %s", e)
            return
        keep = None
        for w in existing:
            if w.get("endpoint") != ch.public_url:
                continue
            status = (w.get("health") or {}).get("status")
            usable = w.get("id") == saved.get("id") and saved.get("secret") and status in (None, "active")
            if usable and keep is None:
                keep = w
                continue
            reason = "duplicate" if usable else (f"health {status}" if status not in (None, "active") else "secret unknown")
            log.warning("deleting webhook %s for %s (%s)", w.get("id"), ch.public_url, reason)
            try:
                self.client.request("DELETE", f"webhook/{w['id']}")
            except ClickUpError as e:
                log.error("cannot delete webhook %s: %s", w.get("id"), e)
        if keep is not None:
            self.webhook_secret = saved["secret"]
            self.webhook_id = keep["id"]
            return
        r = self.client.request("POST", f"team/{self.engine.team}/webhook", json={"endpoint": ch.public_url, "events": WEBHOOK_EVENTS})
        wh = r.get("webhook") or r
        self.webhook_secret = wh.get("secret")
        self.webhook_id = r.get("id") or wh.get("id")
        db.kv_set("webhook", {"id": self.webhook_id, "secret": self.webhook_secret})
        log.info("registered webhook %s -> %s", self.webhook_id, ch.public_url)

    def verify_signature(self, body: bytes, signature: str | None) -> bool:
        if not self.webhook_secret:
            return False
        mac = hmac.new(self.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(mac, (signature or "").strip())

    # ---------------------------------------------------------------- status
    def status(self) -> dict:
        e = self.engine
        conflicts = []
        for rel in list(e.index.notes):
            n = e.index._cache.get(rel)
            if n is not None and n.get("sync_conflict"):
                conflicts.append(rel)
        return {
            "uptime_s": int(time.time() - self.started),
            "dry_run": self.cfg.dry_run,
            "passes": self.pass_count,
            "last_pass": e.last_pass,
            "last_full_pass": self.last_full,
            "last_clickup_success": self.client.last_success,
            "queue_depth": self.q.qsize(),
            "deletion_hold": e.deletion_hold,
            "open_conflicts": conflicts,
            "last_error": e.last_error,
            "last_stats": dict(e.stats),
            "recent": [{"t": int(t), "msg": m} for t, m in list(e.recent)[-50:]],
            "requests": self.client.request_count,
            "webhook": {
                "enabled": self.cfg.changes.webhooks_enabled,
                "id": self.webhook_id,
                "deliveries": self.webhook_deliveries,
                "last_delivery": self.webhook_last or None,
            },
        }

    def healthy(self) -> bool:
        if self.engine.last_error:
            return False
        limit = max(self.cfg.changes.poll_seconds * 5, 600)
        return time.time() - (self.client.last_success or self.started) < limit


def webhook_path(cfg: Config) -> str:
    """Where deliveries are accepted: changes.webhook_path, else public_url's path, else /webhook."""
    from urllib.parse import urlparse

    ch = cfg.changes
    if ch.webhook_path:
        return ch.webhook_path
    if ch.public_url and urlparse(ch.public_url).path not in ("", "/"):
        return urlparse(ch.public_url).path
    return "/webhook"


def build_app(svc: Service):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, PlainTextResponse
    from starlette.routing import Route

    def _lan_only(request: Request) -> bool:
        import ipaddress

        host = request.client.host if request.client else ""
        if host in ("localhost", "testclient"):
            return True
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return ip.is_private or ip.is_loopback or ip.is_link_local

    async def healthz(request: Request):
        ok = svc.healthy()
        return PlainTextResponse("ok" if ok else "unhealthy", status_code=200 if ok else 503)

    async def status(request: Request):
        st = svc.status()
        if "text/html" in request.headers.get("accept", "") and request.query_params.get("format") != "json":
            lines = [f"{k}: {v}" for k, v in st.items() if k != "recent"]
            lines.append("")
            lines.append("recent actions:")
            lines += [f"  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['t']))}  {r['msg']}" for r in st["recent"]]
            return PlainTextResponse("\n".join(lines))
        return JSONResponse(st)

    async def webhook(request: Request):
        body = await request.body()
        if not svc.verify_signature(body, request.headers.get("x-signature")):
            return PlainTextResponse("bad signature", status_code=401)
        try:
            data = json.loads(body)
        except ValueError:
            return PlainTextResponse("bad json", status_code=400)
        ev = data.get("event", "")
        svc.webhook_deliveries += 1
        svc.webhook_last = time.time()
        log.debug("webhook %s %s", ev, data.get("task_id") or "")
        if ev.startswith("task"):
            svc.notify_remote(data.get("task_id"))
        else:
            svc.request_full()
        return PlainTextResponse("ok")

    async def resync(request: Request):
        if not _lan_only(request):
            return PlainTextResponse("forbidden", status_code=403)
        svc.request_full()
        return PlainTextResponse("full resync queued")

    async def confirm(request: Request):
        if not _lan_only(request):
            return PlainTextResponse("forbidden", status_code=403)
        svc.engine.confirm_deletions = True
        svc.request_full()
        return PlainTextResponse("deletions confirmed for the next pass")

    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/status", status),
            Route(webhook_path(svc.cfg), webhook, methods=["POST"]),
            Route("/admin/resync", resync, methods=["POST"]),
            Route("/admin/confirm-deletions", confirm, methods=["POST"]),
        ]
    )


def serve(cfg: Config, client: ClickUpClient, engine: "Engine") -> None:
    import uvicorn

    svc = Service(cfg, client, engine)
    app = build_app(svc)
    svc.setup_webhook()
    svc.start_watcher()
    threading.Thread(target=svc.worker, daemon=True, name="reconciler").start()
    log.info("start: vault=%s workspace=%s dry_run=%s port=%d", cfg.vault_path, engine.team, cfg.dry_run, cfg.http_port)
    uvicorn.run(app, host="0.0.0.0", port=cfg.http_port, log_level="warning")
    svc.stop.set()
