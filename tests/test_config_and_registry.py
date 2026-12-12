"""Unit tests for XDG config resolution, validation, and atomic agent registry."""

import json
import os
import threading
import types

import pytest

from overleaf_mcp.config import Config
from overleaf_mcp.config import validate_agent_id
from overleaf_mcp.registry import AgentConflict
from overleaf_mcp.registry import claim_agent_id
from overleaf_mcp.registry import pid_alive
from overleaf_mcp.registry import read_live_agents
from overleaf_mcp.registry import release_registration
from overleaf_mcp.registry import update_registration


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Points config/state at tmp dirs and clears OVERLEAF_* env leakage."""
    for key in list(os.environ):
        if key.startswith("OVERLEAF_") or key in (
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
        ):
            monkeypatch.delenv(key, raising=False)
    cfg_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("OVERLEAF_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("OVERLEAF_STATE_DIR", str(state_dir))
    (cfg_dir / "agents").mkdir(parents=True)
    return types.SimpleNamespace(cfg_dir=cfg_dir, state_dir=state_dir)


# ---------- Config resolution & validation ----------


def test_global_and_agent_file_and_precedence(isolated, monkeypatch):
    (isolated.cfg_dir / "config.toml").write_text(
        'base_url = "https://ol.example.com/"\nemail = "bot@x.io"\n',
        encoding="utf-8",
    )
    (isolated.cfg_dir / "agents" / "kata.toml").write_text(
        'project_id = "PROJ_KATA"\n', encoding="utf-8"
    )

    cfg = Config.load(agent_id="kata")
    assert cfg.base_url == "https://ol.example.com"
    assert cfg.email == "bot@x.io"
    assert cfg.agent_id == "kata"
    assert cfg.project_id == "PROJ_KATA"
    assert cfg.storage_state == (
        isolated.state_dir / "auth" / "storage_state.json"
    )

    monkeypatch.setenv("OVERLEAF_PROJECT_ID", "PROJ_ENV")
    assert Config.load(agent_id="kata").project_id == "PROJ_ENV"
    assert (
        Config.load(agent_id="kata", project_id="PROJ_ARG").project_id
        == "PROJ_ARG"
    )

    monkeypatch.setenv("OVERLEAF_STORAGE_STATE", "/env/session.json")
    assert (
        str(Config.load(storage_state="/arg/session.json").storage_state)
        == "/arg/session.json"
    )
    assert str(Config.load().storage_state) == "/env/session.json"


@pytest.mark.parametrize(
    "bad_id",
    ["", "../escape", "a/b", "a\\b", "-leading", "has space", "a" * 65, ".dot"],
)
def test_validate_agent_id_rejects_unsafe_values(bad_id):
    with pytest.raises(ValueError, match="Invalid agent_id"):
        validate_agent_id(bad_id)


def test_config_load_rejects_unsafe_agent_id(isolated):
    with pytest.raises(ValueError, match="Invalid agent_id"):
        Config.load(agent_id="../evil")


# ---------- Atomic live agent registry ----------


def _write_agent(state_dir, agent_id, pid, project_id="P"):
    run = state_dir / "run"
    run.mkdir(parents=True, exist_ok=True)
    (run / f"{agent_id}.json").write_text(
        json.dumps({"agent_id": agent_id, "pid": pid, "project_id": project_id}),
        encoding="utf-8",
    )


def test_pid_alive_checks_self_dead_and_invalid():
    assert pid_alive(os.getpid()) is True
    assert pid_alive(2_000_000_000) is False
    assert pid_alive(0) is False
    assert pid_alive(-5) is False
    assert pid_alive(True) is False


def test_read_live_agents_prunes_dead_and_skips_corrupt(isolated):
    _write_agent(isolated.state_dir, "alive", os.getpid())
    _write_agent(isolated.state_dir, "dead", 2_000_000_000)
    (isolated.state_dir / "run" / "corrupt.json").write_text(
        "{not-json", encoding="utf-8"
    )
    live = read_live_agents(isolated.state_dir)
    assert [agent["agent_id"] for agent in live] == ["alive"]
    assert not (isolated.state_dir / "run" / "dead.json").exists()


def test_claim_atomic_conflict_reuse_update_and_safe_release(isolated):
    claimed = claim_agent_id(isolated.state_dir, "kata", project_id="P1")
    assert claimed == "kata"

    with pytest.raises(AgentConflict):
        claim_agent_id(isolated.state_dir, "kata")

    update_registration(isolated.state_dir, "kata", "P2")
    live = read_live_agents(isolated.state_dir)
    assert live == [
        {"agent_id": "kata", "pid": os.getpid(), "project_id": "P2"}
    ]

    # Release deletes our own claim.
    release_registration(isolated.state_dir, "kata")
    assert read_live_agents(isolated.state_dir) == []

    # Release never deletes a claim owned by another PID.
    _write_agent(isolated.state_dir, "other", os.getpid() + 1)
    release_registration(isolated.state_dir, "other")
    assert (isolated.state_dir / "run" / "other.json").exists()

    # Stale dead registration can be reclaimed.
    _write_agent(isolated.state_dir, "stale", 2_000_000_000)
    assert claim_agent_id(isolated.state_dir, "stale") == "stale"


def test_claim_auto_assigns_distinct_free_names(isolated):
    first = claim_agent_id(isolated.state_dir, "")
    second = claim_agent_id(isolated.state_dir, "")
    assert first != second


def test_concurrent_claims_allow_only_one_winner(isolated):
    barrier = threading.Barrier(8)
    winners: list[str] = []
    conflicts: list[Exception] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            name = claim_agent_id(isolated.state_dir, "race-bot")
            with lock:
                winners.append(name)
        except AgentConflict as exc:
            with lock:
                conflicts.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert winners == ["race-bot"]
    assert len(conflicts) == 7
