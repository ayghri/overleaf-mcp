"""Unit tests for XDG config resolution and the agent-id registry/conflict guard.

Config.load resolves from CLI args > env > per-agent file > global file > default,
and each running server claims a unique agent id in the state registry so two
agents can never share an identity.
"""

import json
import os
import types

import pytest

from overleaf_mcp.client import OverleafClient
from overleaf_mcp.config import Config
from overleaf_mcp.registry import AgentConflict
from overleaf_mcp.registry import pid_alive
from overleaf_mcp.registry import read_live_agents


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Point config/state at tmp dirs and clear OVERLEAF_* env leakage (.env)."""
    for key in list(os.environ):
        if key.startswith("OVERLEAF_") or key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            monkeypatch.delenv(key, raising=False)
    cfg_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("OVERLEAF_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("OVERLEAF_STATE_DIR", str(state_dir))
    (cfg_dir / "agents").mkdir(parents=True)
    return types.SimpleNamespace(cfg_dir=cfg_dir, state_dir=state_dir)


# ---------- Config resolution ----------

def test_global_and_agent_file(isolated):
    (isolated.cfg_dir / "config.toml").write_text(
        'base_url = "https://ol.example.com"\nemail = "bot@x.io"\n'
    )
    (isolated.cfg_dir / "agents" / "kata.toml").write_text('project_id = "PROJ_KATA"\n')

    cfg = Config.load(agent_id="kata")
    assert cfg.base_url == "https://ol.example.com"
    assert cfg.email == "bot@x.io"
    assert cfg.agent_id == "kata"
    assert cfg.project_id == "PROJ_KATA"  # from the agent file
    assert cfg.storage_state == isolated.state_dir / "auth" / "storage_state.json"


def test_precedence_arg_beats_agent_file(isolated):
    (isolated.cfg_dir / "agents" / "kata.toml").write_text('project_id = "PROJ_KATA"\n')
    cfg = Config.load(agent_id="kata", project_id="PROJ_OVERRIDE")
    assert cfg.project_id == "PROJ_OVERRIDE"


def test_precedence_env_beats_agent_file(isolated, monkeypatch):
    (isolated.cfg_dir / "agents" / "kata.toml").write_text('project_id = "PROJ_KATA"\n')
    monkeypatch.setenv("OVERLEAF_PROJECT_ID", "PROJ_ENV")
    assert Config.load(agent_id="kata").project_id == "PROJ_ENV"


def test_defaults_when_nothing_set(isolated):
    cfg = Config.load()
    assert cfg.base_url == "https://www.overleaf.com"
    assert cfg.agent_id == ""
    assert cfg.project_id == ""


def test_storage_state_defaults_to_xdg(isolated):
    cfg = Config.load()
    assert cfg.storage_state == isolated.state_dir / "auth" / "storage_state.json"


def test_storage_state_override_precedence(isolated, monkeypatch):
    # explicit arg (--auth-file) > env > XDG default
    monkeypatch.setenv("OVERLEAF_STORAGE_STATE", "/env/session.json")
    assert str(Config.load(storage_state="/arg/session.json").storage_state) == "/arg/session.json"
    assert str(Config.load().storage_state) == "/env/session.json"


# ---------- registry + conflict guard ----------

def _write_agent(state_dir, agent_id, pid):
    run = state_dir / "run"
    run.mkdir(parents=True, exist_ok=True)
    (run / f"{agent_id}.json").write_text(
        json.dumps({"agent_id": agent_id, "pid": pid, "project_id": "P"})
    )


def test_pid_alive_self_and_dead():
    assert pid_alive(os.getpid()) is True
    assert pid_alive(2_000_000_000) is False  # unused, out-of-range pid


def test_read_live_agents_prunes_dead(isolated):
    _write_agent(isolated.state_dir, "alive", os.getpid())
    _write_agent(isolated.state_dir, "dead", 2_000_000_000)
    live = read_live_agents(isolated.state_dir)
    assert [a["agent_id"] for a in live] == ["alive"]
    # the dead entry is pruned from disk
    assert not (isolated.state_dir / "run" / "dead.json").exists()


def _stub_client(state_dir):
    stub = OverleafClient.__new__(OverleafClient)
    stub.cfg = types.SimpleNamespace(state_dir=state_dir)
    return stub


def test_claim_conflicts_with_live_agent(isolated):
    _write_agent(isolated.state_dir, "kata", os.getpid())
    with pytest.raises(AgentConflict):
        _stub_client(isolated.state_dir)._claim_agent_id("kata")


def test_claim_reuses_id_of_dead_agent(isolated):
    _write_agent(isolated.state_dir, "kata", 2_000_000_000)  # stale
    assert _stub_client(isolated.state_dir)._claim_agent_id("kata") == "kata"


def test_claim_picks_free_name_when_unspecified(isolated):
    got = _stub_client(isolated.state_dir)._claim_agent_id("")
    assert got  # some friendly name
    _write_agent(isolated.state_dir, got, os.getpid())
    # a second unnamed agent must not reuse the live name
    assert _stub_client(isolated.state_dir)._claim_agent_id("") != got
