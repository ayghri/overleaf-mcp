"""The live presence harness must not create duplicate browser sessions."""

import json
import os

import pytest

from scripts.browser_session_lease import BrowserSessionLease


def test_second_live_session_is_refused_while_first_holds_lease(tmp_path):
    path = tmp_path / 'session.lock'
    with (
        BrowserSessionLease(path),
        pytest.raises(RuntimeError, match='already running'),
        BrowserSessionLease(path),
    ):
        pytest.fail('Duplicate session acquired the browser lease')


def test_closed_session_releases_lease_without_removing_lock_file(tmp_path):
    path = tmp_path / 'session.lock'
    with BrowserSessionLease(path):
        assert path.exists()
    assert path.exists()
    with BrowserSessionLease(path):
        assert json.loads(path.read_text())['pid'] == os.getpid()


def test_adopted_live_session_blocks_duplicate_without_os_lock(tmp_path):
    path = tmp_path / 'session.lock'
    path.write_text(json.dumps({'pid': os.getpid()}))
    with pytest.raises(RuntimeError, match='already running'), BrowserSessionLease(path):
        pytest.fail('Existing live process was ignored')


def test_dead_process_record_does_not_block_recovery(tmp_path):
    path = tmp_path / 'session.lock'
    path.write_text(json.dumps({'pid': 2_000_000_000}))
    with BrowserSessionLease(path):
        assert json.loads(path.read_text())['pid'] == os.getpid()
