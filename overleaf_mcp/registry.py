"""Live agent registry: which agents are running, and on what project.

Each running server atomically claims ``state/run/<agent_id>.json`` containing
``{agent_id, pid, project_id}``. ``read_live_agents`` returns live entries and
prunes dead PIDs; claiming an already-live agent id raises ``AgentConflict`` so
two servers never share an identity.
"""

import contextlib
import ctypes
import json
import os
import random
import secrets
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

from .config import validate_agent_id

if sys.platform != "win32":
    import fcntl
else:
    fcntl = None  # type: ignore[assignment]

# Friendly identities assigned when no --agent-id is provided.
BOT_NAMES = (
    "fox",
    "owl",
    "wren",
    "lynx",
    "sage",
    "jay",
    "ember",
    "otter",
    "heron",
    "raven",
    "finch",
    "moth",
    "cedar",
    "flint",
    "koi",
    "mica",
    "sol",
    "vale",
)

_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259
_PROCESS_LOCK = threading.Lock()


class AgentConflict(RuntimeError):
    """Raised when a requested agent-id is already claimed by a live instance."""


def pid_alive(pid: int) -> bool:
    """Returns True if a process with ``pid`` currently exists."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists, owned by another user.
    except OSError:
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(
        _WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid
    )
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == _WIN_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _run_file(state_dir: Path, agent_id: str) -> Path:
    return state_dir / "run" / f"{agent_id}.json"


@contextlib.contextmanager
def _registry_lock(state_dir: Path) -> Iterator[None]:
    """Serializes claim/update/release across both threads and processes."""
    run_dir = state_dir / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    with _PROCESS_LOCK:
        if fcntl is None:
            yield
            return
        lock_path = run_dir / ".registry.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_entry(path: Path) -> dict | None:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def _write_atomic(path: Path, payload: dict) -> None:
    """Writes ``payload`` via a private temp file and atomic ``replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    data = json.dumps(payload).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    try:
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _is_entry_live(info: dict | None) -> bool:
    if info is None:
        return False
    pid = info.get("pid")
    return isinstance(pid, int) and not isinstance(pid, bool) and pid_alive(pid)


def read_live_agents(state_dir: Path) -> list[dict]:
    """Returns registered live agents, pruning stale entries from disk.

    Args:
        state_dir: Overleaf MCP XDG state directory.

    Returns:
        List of ``{agent_id, pid, project_id}`` dictionaries for live processes.
    """
    run_dir = state_dir / "run"
    live: list[dict] = []
    if not run_dir.is_dir():
        return live
    for entry in sorted(run_dir.glob("*.json")):
        info = _read_entry(entry)
        if info is None:
            continue
        if _is_entry_live(info):
            live.append(info)
        else:
            with contextlib.suppress(OSError):
                entry.unlink()
    return live


def _try_claim_locked(path: Path, payload: dict) -> bool:
    """Claims ``path`` while holding ``_registry_lock``; returns False if live."""
    if path.exists() and _is_entry_live(_read_entry(path)):
        return False
    _write_atomic(path, payload)
    return True


def claim_agent_id(
    state_dir: Path, requested: str, project_id: str = ""
) -> str:
    """Atomically claims an agent id in ``state_dir/run/``.

    Args:
        state_dir: Overleaf MCP XDG state directory.
        requested: Explicit agent id, or ``""`` to pick a free friendly name.
        project_id: Initial project id recorded in the registry entry.

    Returns:
        The claimed agent identifier.

    Raises:
        ValueError: If ``requested`` is not a valid agent identifier.
        AgentConflict: If ``requested`` is already claimed by a live process.
    """
    pid = os.getpid()
    if requested:
        validate_agent_id(requested)
        payload = {
            "agent_id": requested,
            "pid": pid,
            "project_id": project_id,
        }
        with _registry_lock(state_dir):
            if not _try_claim_locked(_run_file(state_dir, requested), payload):
                raise AgentConflict(
                    f"agent-id {requested!r} is already running. Pass a "
                    "different --agent-id, or stop the other instance "
                    "(overleaf-mcp --list-agents)."
                )
        return requested

    with _registry_lock(state_dir):
        live = {agent["agent_id"] for agent in read_live_agents(state_dir)}
        candidates = [
            name
            for name in random.sample(BOT_NAMES, len(BOT_NAMES))
            if name not in live
        ]
        candidates.append(f"agent-{pid}")
        for candidate in candidates:
            payload = {
                "agent_id": candidate,
                "pid": pid,
                "project_id": project_id,
            }
            if _try_claim_locked(_run_file(state_dir, candidate), payload):
                return candidate
    raise AgentConflict("Could not claim a unique agent-id.")


def update_registration(
    state_dir: Path, agent_id: str, project_id: str
) -> None:
    """Atomically updates the active project recorded for ``agent_id``."""
    validate_agent_id(agent_id)
    payload = {
        "agent_id": agent_id,
        "pid": os.getpid(),
        "project_id": project_id,
    }
    with contextlib.suppress(OSError), _registry_lock(state_dir):
        _write_atomic(_run_file(state_dir, agent_id), payload)


def release_registration(state_dir: Path, agent_id: str) -> None:
    """Removes ``agent_id``'s registry file only if owned by this process."""
    if not agent_id:
        return
    with contextlib.suppress(OSError), _registry_lock(state_dir):
        path = _run_file(state_dir, agent_id)
        info = _read_entry(path)
        if info is not None and info.get("pid") != os.getpid():
            return
        path.unlink()
