"""Configuration: XDG config/state dirs, a global file, and per-agent files.

Layout (created on first use):

    $XDG_CONFIG_HOME/overleaf-mcp/            (default ~/.config/overleaf-mcp)
        config.toml            base_url, email, password (login-form prefill)
        agents/<agent_id>.toml project_id
    $XDG_STATE_HOME/overleaf-mcp/             (default ~/.local/state/overleaf-mcp)
        auth/storage_state.json    session cookie (shared across agents)
        run/<agent_id>.json        live registry: agent_id -> project (+ pid)
        agents/<agent_id>.project  last runtime project selection

Each running server is one agent, identified by ``--agent-id`` (or
``OVERLEAF_AGENT_ID``); the server is project-agnostic and picks its project at
runtime (``select_project``), optionally starting from a pinned default.
Resolution precedence: explicit arg > env var > agent file > global file >
default.
"""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # Convenience for local dev; absent in an installed deployment.

DEFAULT_BASE_URL = "https://www.overleaf.com"
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def validate_agent_id(agent_id: str) -> str:
    """Validates an agent identifier so it is safe in file paths and markers.

    Args:
        agent_id: Candidate agent identifier.

    Returns:
        The validated agent identifier.

    Raises:
        ValueError: If ``agent_id`` contains path separators, whitespace, or
            disallowed characters.
    """
    if not _AGENT_ID_RE.match(agent_id):
        raise ValueError(
            f"Invalid agent_id {agent_id!r}: must start with an alphanumeric "
            "character and contain only ASCII letters, digits, '-' or '_' "
            "(max 64 characters)."
        )
    return agent_id


def config_dir() -> Path:
    """Returns the XDG config directory holding ``config.toml`` and ``agents/``."""
    if override := os.environ.get("OVERLEAF_CONFIG_DIR"):
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "overleaf-mcp"


def state_dir() -> Path:
    """Returns the XDG state directory holding ``auth/``, ``run/``, and state."""
    if override := os.environ.get("OVERLEAF_STATE_DIR"):
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME") or (
        Path.home() / ".local" / "state"
    )
    return Path(base) / "overleaf-mcp"


def _read_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


@dataclass(frozen=True)
class Config:
    """Resolved settings for one agent (one running server)."""

    base_url: str
    email: str
    password: str
    project_id: str
    agent_id: str
    config_dir: Path
    state_dir: Path
    storage_state: Path

    @classmethod
    def load(
        cls,
        agent_id: str | None = None,
        project_id: str | None = None,
        storage_state: str | None = None,
    ) -> "Config":
        """Loads configuration using arg > env > agent file > global > default."""
        cfg_dir = config_dir()
        st_dir = state_dir()
        glob = _read_toml(cfg_dir / "config.toml")

        resolved_agent_id = (
            agent_id
            or os.environ.get("OVERLEAF_AGENT_ID")
            or os.environ.get("OVERLEAF_BOT_ID")  # Legacy env name.
            or glob.get("default_agent")
            or ""
        )
        if resolved_agent_id:
            validate_agent_id(resolved_agent_id)
        agent = (
            _read_toml(cfg_dir / "agents" / f"{resolved_agent_id}.toml")
            if resolved_agent_id
            else {}
        )

        base_url = (
            os.environ.get("OVERLEAF_BASE_URL")
            or glob.get("base_url")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        resolved_project_id = (
            project_id
            or os.environ.get("OVERLEAF_PROJECT_ID")
            or agent.get("project_id")
            or ""
        )
        resolved_storage = Path(
            storage_state
            or os.environ.get("OVERLEAF_STORAGE_STATE")
            or glob.get("storage_state")
            or (st_dir / "auth" / "storage_state.json")
        )
        return cls(
            base_url=base_url,
            email=os.environ.get("OVERLEAF_EMAIL") or glob.get("email") or "",
            password=(
                os.environ.get("OVERLEAF_PASSWORD")
                or glob.get("password")
                or ""
            ),
            project_id=resolved_project_id,
            agent_id=resolved_agent_id,
            config_dir=cfg_dir,
            state_dir=st_dir,
            storage_state=resolved_storage,
        )
