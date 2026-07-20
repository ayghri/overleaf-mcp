"""Configuration: XDG config/state dirs, a global file, and per-agent files.

Layout (created on first use):

    $XDG_CONFIG_HOME/overleaf-mcp/            (default ~/.config/overleaf-mcp)
        config.toml            base_url, email, password (login-form prefill)
        agents/<agent_id>.toml project_id (+ optional presence_name)
    $XDG_STATE_HOME/overleaf-mcp/             (default ~/.local/state/overleaf-mcp)
        auth/storage_state.json    session cookie (shared across agents)
        run/<agent_id>.json        live registry: agent_id -> project (+ pid)
        agents/<agent_id>.project  last runtime project selection

Each running server is one agent, identified by --agent-id (or OVERLEAF_AGENT_ID);
the server is project-agnostic and picks its project at runtime (select_project),
optionally starting from a pinned default. Resolution precedence for a value:
explicit arg > env var > agent file > global file > default. A pip/uvx install
has no repo dir, so nothing is read from the
working directory except an optional .env for local development.
"""

import os
from dataclasses import dataclass
from pathlib import Path

import tomllib
from dotenv import load_dotenv

load_dotenv()  # convenience for local dev; absent in an installed deployment

DEFAULT_BASE_URL = "https://www.overleaf.com"


def config_dir() -> Path:
    """Directory holding config.toml and agents/ (XDG config)."""
    if override := os.environ.get("OVERLEAF_CONFIG_DIR"):
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "overleaf-mcp"


def state_dir() -> Path:
    """Directory holding auth/, run/ and agents/ selections (XDG state)."""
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
        cfg_dir = config_dir()
        st_dir = state_dir()
        glob = _read_toml(cfg_dir / "config.toml")

        agent_id = (
            agent_id
            or os.environ.get("OVERLEAF_AGENT_ID")
            or os.environ.get("OVERLEAF_BOT_ID")  # legacy name
            or glob.get("default_agent")
            or ""
        )
        agent = (
            _read_toml(cfg_dir / "agents" / f"{agent_id}.toml")
            if agent_id
            else {}
        )

        base_url = (
            os.environ.get("OVERLEAF_BASE_URL")
            or glob.get("base_url")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        project_id = (
            project_id
            or os.environ.get("OVERLEAF_PROJECT_ID")
            or agent.get("project_id")
            or ""
        )
        storage_state = Path(
            storage_state
            or os.environ.get("OVERLEAF_STORAGE_STATE")
            or glob.get("storage_state")
            or (st_dir / "auth" / "storage_state.json")  # XDG default fallback
        )
        return cls(
            base_url=base_url,
            email=os.environ.get("OVERLEAF_EMAIL") or glob.get("email") or "",
            password=os.environ.get("OVERLEAF_PASSWORD")
            or glob.get("password")
            or "",
            project_id=project_id,
            agent_id=agent_id,
            config_dir=cfg_dir,
            state_dir=st_dir,
            storage_state=storage_state,
        )

    @classmethod
    def from_env(cls) -> "Config":
        """Backwards-compatible alias for load() with no explicit agent/project."""
        return cls.load()
