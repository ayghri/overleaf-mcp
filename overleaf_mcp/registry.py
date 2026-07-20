"""Live agent registry: which agents are running, and on what project.

Each running server records `state/run/<agent_id>.json = {agent_id, pid,
project_id}`. `read_live_agents` returns the live ones, pruning stale entries by
process liveness; a requested agent id that is already live is refused
(`AgentConflict`), so two agents can never share one identity. All state lives on
disk, so these work without constructing a client (e.g. `--list-agents`).
"""

import contextlib
import json
import os
from pathlib import Path

# Friendly identities assigned to an agent when no --agent-id is given.
BOT_NAMES = (
    "fox", "owl", "wren", "lynx", "sage", "jay", "ember", "otter", "heron",
    "raven", "finch", "moth", "cedar", "flint", "koi", "mica", "sol", "vale")


class AgentConflict(RuntimeError):
    """Raised when a requested agent-id is already claimed by a live instance."""


def pid_alive(pid: int) -> bool:
    """True if a process with `pid` currently exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except (OSError, TypeError):
        return False
    return True


def read_live_agents(state_dir: Path) -> list[dict]:
    """Registered agents whose process is still alive (pruning stale entries).

    Each entry: {agent_id, pid, project_id}. Reads the run/ registry under the
    state dir; safe to call without constructing a client.
    """
    run_dir = state_dir / "run"
    live: list[dict] = []
    if not run_dir.is_dir():
        return live
    for entry in sorted(run_dir.glob("*.json")):
        try:
            info = json.loads(entry.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(info.get("pid"), int) and pid_alive(info["pid"]):
            live.append(info)
        else:
            with contextlib.suppress(OSError):
                entry.unlink()
    return live
