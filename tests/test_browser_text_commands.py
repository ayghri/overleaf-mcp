"""Execute browser replacement guards against a synthetic immutable text model."""

import hashlib
import json
import subprocess

import pytest

from overleaf_mcp.textops import diff_to_editor_changes
from scripts.browser_heading_commands import READ_FILE
from scripts.browser_heading_commands import REPLACE_TEXT

_HARNESS = r"""
const {webcrypto: crypto} = require('node:crypto');
const payload = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
let text = payload.text, calls = 0, changes = [];
function docFor(value) {
    return {toString: () => value, lines: value.split('\n').length,
        lineAt: position => ({number: value.slice(0, position).split('\n').length})};
}
const view = {dom: {isConnected: true}, state: {doc: docFor(text)}, focus() {},
    dispatch(transaction) {
        calls++;
        changes = transaction.changes;
        for (const {from, to, insert} of changes.slice().reverse()) {
            text = text.slice(0, from) + insert + text.slice(to);
        }
        this.state.doc = docFor(text);
    }};
const window = {overleaf: {unstable: {store: {items: new Map([
    ['editor.view', {value: view}], ['editor.open_doc_name', {value: 'main.tex'}],
    ['editor.open_doc_id', {value: 'test-document'}]
])}}}};
const document = {querySelector: () => payload.reviewing};
const operation = eval('(' + payload.operation + ')');
operation(payload.request).then(result => {
    console.log(JSON.stringify({result, text, calls, changes}));
}).catch(() => { process.exitCode = 1; });
"""


@pytest.fixture(scope='module')
def javascript_runtime():
    """Uses Playwright's bundled Node without launching a browser."""
    driver = pytest.importorskip('playwright._impl._driver')
    node, _ = driver.compute_driver_executable()
    return node


def replace(runtime, text, old_text, new_text, reviewing=True, **overrides):
    """Runs a replacement with exact snapshot preconditions."""
    request = {
        'document': 'main.tex', 'old_text': old_text, 'new_text': new_text,
        'expected_hash': hashlib.sha256(text.encode()).hexdigest(),
        'changes': diff_to_editor_changes(old_text, new_text), **overrides,
    }
    completed = subprocess.run(
        [runtime, '-e', _HARNESS],
        input=json.dumps({'operation': REPLACE_TEXT, 'text': text,
                          'request': request, 'reviewing': reviewing}),
        capture_output=True, text=True, timeout=10, check=True,
    )
    return json.loads(completed.stdout)


def test_exact_replacement_preserves_surrounding_text(javascript_runtime):
    result = replace(javascript_runtime, 'Before\nOld sentence.\nAfter',
                     'Old sentence.', 'New sentence.')
    assert result['text'] == 'Before\nNew sentence.\nAfter'
    assert result['calls'] == 1
    assert result['result']['line'] == 2
    assert result['result']['sync_status'] == 'pending'


@pytest.mark.parametrize(('overrides', 'code'), [
    ({'expected_hash': '0' * 64}, 'conflict'),
    ({'document': 'other.tex'}, 'conflict'),
    ({'nth': 0}, 'invalid_occurrence'),
    ({'nth': 2}, 'invalid_occurrence'),
])
def test_failed_preconditions_submit_zero_edits(javascript_runtime, overrides, code):
    result = replace(javascript_runtime, 'Old sentence.', 'Old sentence.',
                     'New sentence.', **overrides)
    assert result['result']['code'] == code
    assert result['calls'] == 0
    assert result['text'] == 'Old sentence.'


def test_ambiguous_replacement_requires_explicit_occurrence(javascript_runtime):
    result = replace(javascript_runtime, 'old and old', 'old', 'new')
    assert result['result']['code'] == 'ambiguous_target'
    assert result['calls'] == 0
    result = replace(javascript_runtime, 'old and old', 'old', 'new', nth=2)
    assert result['text'] == 'old and new'


def test_review_mode_is_required(javascript_runtime):
    result = replace(javascript_runtime, 'old', 'old', 'new', reviewing=False)
    assert result['result']['code'] == 'review_mode_required'
    assert result['calls'] == 0


def test_absent_text_and_noops_submit_zero_edits(javascript_runtime):
    result = replace(javascript_runtime, 'old', 'missing', 'new')
    assert result['result']['code'] == 'target_not_found'
    assert result['calls'] == 0
    result = replace(javascript_runtime, 'old', 'old', 'old')
    assert result['result'] == {'changed': False}
    assert result['calls'] == 0


def test_deletion_and_unicode_boundaries(javascript_runtime):
    result = replace(javascript_runtime, 'café old 世界', 'old', '')
    assert result['text'] == 'café  世界'
    result = replace(javascript_runtime, 'old', 'old', '😀')
    assert result['result']['code'] == 'unsupported_non_bmp'
    assert result['calls'] == 0


def test_intro_to_introduction_inserts_only_duction(javascript_runtime):
    old = 'This is the first line of the intro section.'
    new = 'This is the first line of the introduction section.'
    source = 'Prefix\n' + old + '\nSuffix'
    result = replace(javascript_runtime, source, old, new)
    position = source.index('intro') + len('intro')
    assert result['changes'] == [{'from': position, 'to': position, 'insert': 'duction'}]
    assert result['result']['inserted_characters'] == 7
    assert result['result']['deleted_characters'] == 0


def test_multiple_differences_preserve_unchanged_middle(javascript_runtime):
    old, new = 'red middle blue', 'green middle black'
    result = replace(javascript_runtime, old, old, new)
    start, end = old.index(' middle '), old.index(' middle ') + len(' middle ')
    assert result['text'] == new
    assert all(change['to'] <= start or change['from'] >= end for change in result['changes'])


def test_unchanged_astral_prefix_uses_correct_utf16_offsets(javascript_runtime):
    result = replace(javascript_runtime, '😀 intro end', '😀 intro end', '😀 introduction end')
    assert result['text'] == '😀 introduction end'
    assert result['changes'] == [{'from': 8, 'to': 8, 'insert': 'duction'}]


def test_bounded_read_hashes_entire_document_without_editing(javascript_runtime):
    text = 'first\nsecond\nthird'
    completed = subprocess.run(
        [javascript_runtime, '-e', _HARNESS],
        input=json.dumps({'operation': READ_FILE, 'text': text, 'reviewing': True,
                          'request': {'document': 'main.tex', 'start_line': 2,
                                      'end_line': 2, 'max_chars': 3}}),
        capture_output=True, text=True, timeout=10, check=True,
    )
    result = json.loads(completed.stdout)
    assert result['result']['content'] == 'sec'
    assert result['result']['hash'] == hashlib.sha256(text.encode()).hexdigest()
    assert result['result']['truncated'] is True
    assert result['calls'] == 0
