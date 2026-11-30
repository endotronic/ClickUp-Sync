"""Remove the scratch test space (and everything in it) created during development.

Usage: uv run python scripts/cleanup_test.py [--yes]
Only touches a space whose name is exactly SCRATCH_SPACE.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clickup_sync.api.client import ClickUpClient  # noqa: E402
from clickup_sync.config import load_env_file  # noqa: E402

SCRATCH_SPACE = "zz-clickup-sync-test"


def main() -> None:
    load_env_file(os.environ.get("CLICKUP_ENV_FILE", ".env"))
    c = ClickUpClient(os.environ["CLICKUP_API_KEY"])
    team = os.environ.get("CLICKUP_WORKSPACE_ID") or str(c.teams()[0]["id"])
    for sp in c.spaces(team) + c.spaces(team, archived=True):
        if sp["name"] != SCRATCH_SPACE:
            continue
        print(f"scratch space {sp['id']} {sp['name']!r}")
        if "--yes" in sys.argv:
            c.request("DELETE", f"space/{sp['id']}")
            print("  deleted")
        else:
            print("  (dry run; pass --yes to delete)")


if __name__ == "__main__":
    main()
