"""Command-line entry point."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .api.client import ClickUpClient
from .config import Config, load_config, load_env_file


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-5s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _client(cfg: Config) -> ClickUpClient:
    if not cfg.token:
        sys.exit("No ClickUp token: set CLICKUP_API_KEY (or CLICKUP_TOKEN)")
    return ClickUpClient(cfg.token, dry_run=cfg.dry_run)


def _resolve_workspace(cfg: Config, client: ClickUpClient) -> str:
    if cfg.workspace_id:
        return cfg.workspace_id
    teams = client.teams()
    if len(teams) != 1:
        sys.exit(f"Several workspaces available; set workspace_id: {[(t['id'], t['name']) for t in teams]}")
    cfg.workspace_id = str(teams[0]["id"])
    return cfg.workspace_id


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="clickup-sync")
    p.add_argument("-c", "--config", default=None, help="config YAML (default: $CLICKUP_SYNC_CONFIG or ./config.yaml)")
    p.add_argument("--env-file", default=None, help="load KEY=VALUE secrets from this file")
    p.add_argument("--vault", default=None, help="override vault_path")
    p.add_argument("--state", default=None, help="override state_path")
    p.add_argument("--dry-run", action="store_true", default=None)
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--confirm-deletions", action="store_true", help="allow this run to exceed deletions.max_per_pass")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("export-snapshot", help="write a full JSON backup of the workspace")
    s.add_argument("--out", default="snapshots")
    s.add_argument("--quick", action="store_true", help="skip per-task detail fetches")
    o = sub.add_parser("outline", help="turn a Markdown bullet outline into lists and task notes (idempotent)")
    o.add_argument("file", help="the outline (.md); '-' reads stdin")
    o.add_argument("--into", required=True, help="the space's folder under the sync directory, e.g. 'Home Lab'")
    o.add_argument("--priority", help="urgent | high | normal | low")
    o.add_argument("--assignee", help="a workspace member's name, or 'me' for the token's user")
    o.add_argument("--status", help="status for newly created tasks (default: the list's default)")
    sub.add_parser("pull", help="one pass: ClickUp -> vault only")
    sub.add_parser("push", help="one pass: vault -> ClickUp only")
    sub.add_parser("sync", help="one full two-way pass")
    sub.add_parser("serve", help="run the long-lived service")
    sub.add_parser("doctor", help="check token, workspace and config")
    args = p.parse_args(argv)

    import os

    if args.env_file:
        load_env_file(args.env_file)
    cfg_path = args.config or os.environ.get("CLICKUP_SYNC_CONFIG") or ("config.yaml" if Path("config.yaml").exists() else None)
    cfg = load_config(cfg_path, {"vault_path": args.vault, "state_path": args.state, "dry_run": args.dry_run})
    _setup_logging("DEBUG" if args.verbose else cfg.log_level)
    log = logging.getLogger("clickup_sync")

    client = _client(cfg)
    team = _resolve_workspace(cfg, client)

    if args.cmd == "export-snapshot":
        from .snapshot import export_snapshot

        export_snapshot(client, team, Path(args.out), full_tasks=not args.quick)
        return
    if args.cmd == "outline":
        from .outline import run_outline

        assignee = args.assignee
        if assignee and assignee.casefold() == "me":
            u = client.user()
            assignee = u.get("username") or u.get("email")
        plan = run_outline(cfg, args.file, args.into, priority=args.priority, assignee=assignee, status=args.status)
        for c in plan.created:
            log.info("created %s", c)
        for u in plan.updated:
            log.info("updated %s", u)
        for w in plan.warnings:
            log.warning("%s", w)
        log.info("outline: %d created, %d updated, %d unchanged%s", len(plan.created), len(plan.updated), plan.unchanged,
                 " (dry run)" if cfg.dry_run else "; the sync service pushes them to ClickUp")
        return
    if args.cmd == "doctor":
        u = client.user()
        log.info("token ok: user %s (%s); workspace %s", u.get("username"), u.get("id"), team)
        for sp in client.spaces(team):
            sc = cfg.space_for(sp["id"], sp["name"])
            log.info("space %s %r: %s", sp["id"], sp["name"], sc.mode if sc else "not synced")
        return

    from .engine import Engine

    engine = Engine(cfg, client)
    engine.confirm_deletions = args.confirm_deletions
    if args.cmd == "pull":
        engine.run_pass(pull=True, push=False)
    elif args.cmd == "push":
        engine.run_pass(pull=False, push=True)
    elif args.cmd == "sync":
        engine.run_pass(pull=True, push=True)
    elif args.cmd == "serve":
        from .service import serve

        serve(cfg, client, engine)


if __name__ == "__main__":
    main()
