"""Offline checks that browser-probe evidence cannot match unrelated events."""

import json

from scripts.probe_browser_edit import FrameMonitor


class PageStub:
    """Accepts a socket listener without starting a browser."""

    def on(self, _name, _callback):
        """Registers no real handlers in offline tests."""


def event_frame(name, args, acknowledgement=''):
    """Builds the legacy browser collaboration envelope."""
    return f'5:{acknowledgement}::' + json.dumps({'name': name, 'args': args})


def test_cursor_evidence_requires_expected_document_and_coordinates():
    monitor = FrameMonitor(PageStub())
    monitor.expect_position('test-doc', 0, 3)
    for position in (
        {'doc_id': 'other-doc', 'row': 0, 'column': 3},
        {'doc_id': 'test-doc', 'row': 1, 'column': 3},
        {'doc_id': 'test-doc', 'row': 0, 'column': 0},
    ):
        monitor._frame(event_frame('clientTracking.clientUpdated', [position]), sent=False)
        assert not monitor.cursor_received.is_set()


def test_nested_remote_position_is_recognized():
    monitor = FrameMonitor(PageStub())
    monitor.expect_position('test-doc', 0, 3)
    frame = event_frame('clientTracking.clientUpdated', [
        'test-client', {'position': {'doc_id': 'test-doc', 'row': 0, 'column': 3}},
    ])
    monitor._frame(frame.encode(), sent=False)
    assert monitor.cursor_received.is_set()
    assert not monitor.cursor_sent.is_set()


def test_connected_user_list_is_not_cursor_movement_evidence():
    monitor = FrameMonitor(PageStub())
    monitor.expect_position('test-doc', 0, 3)
    monitor._frame(event_frame('clientTracking.getConnectedUsers', [
        {'doc_id': 'test-doc', 'row': 0, 'column': 3},
    ]), sent=False)
    assert not monitor.cursor_received.is_set()


def test_transport_ack_requires_a_matching_submitted_edit():
    monitor = FrameMonitor(PageStub())
    monitor._frame(event_frame('joinDoc', [], '1+'), sent=True)
    monitor._frame('6:::1+[null]', sent=False)
    assert not monitor.acknowledged.is_set()
    monitor._frame(event_frame('applyOtUpdate', [], '2+'), sent=True)
    monitor._frame('6:::3+[null]', sent=False)
    assert not monitor.acknowledged.is_set()
    monitor._frame('6:::2+[null]', sent=False)
    assert monitor.acknowledged.is_set()


def test_malformed_and_heartbeat_frames_provide_no_evidence():
    monitor = FrameMonitor(PageStub())
    for frame in ('2::', '5:::not-json', '', 'malformed'):
        monitor._frame(frame, sent=False)
    assert not monitor.cursor_received.is_set()
    assert not monitor.acknowledged.is_set()


def test_new_expected_position_discards_previous_cursor_evidence():
    monitor = FrameMonitor(PageStub())
    monitor.expect_position('test-doc', 0, 3)
    monitor._frame(event_frame('clientTracking.updatePosition', [
        {'doc_id': 'test-doc', 'row': 0, 'column': 3},
    ]), sent=True)
    assert monitor.cursor_sent.is_set()
    monitor.expect_position('test-doc', 0, 4)
    assert not monitor.cursor_sent.is_set()
