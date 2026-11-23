"""Browser-side inspection and minimal hash-guarded tracked replacement."""

_HELPERS = r"""
function liveEditor() {
    const items = window.overleaf.unstable.store.items;
    const view = items.get('editor.view')?.value;
    if (!view?.dom.isConnected) throw new Error('Editor unavailable');
    const doc = view.state.doc;
    return {items, view, doc, text: doc.toString()};
}
async function textHash(text) {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    return Array.from(new Uint8Array(digest),
        byte => byte.toString(16).padStart(2, '0')).join('');
}
function dispatchMinimal(view, from, oldText, newText, changes) {
    if (!Array.isArray(changes)) return {code: 'invalid_changes', changed: false};
    let rebuilt = '', position = 0;
    for (const change of changes) {
        if (!Number.isInteger(change.from) || !Number.isInteger(change.to)
            || change.from < position || change.to < change.from || change.to > oldText.length
            || typeof change.insert !== 'string') {
            return {code: 'invalid_changes', changed: false};
        }
        if (/[\uD800-\uDBFF][\uDC00-\uDFFF]/.test(change.insert)) {
            return {code: 'unsupported_non_bmp', changed: false};
        }
        rebuilt += oldText.slice(position, change.from) + change.insert;
        position = change.to;
    }
    rebuilt += oldText.slice(position);
    if (rebuilt !== newText) return {code: 'invalid_changes', changed: false};
    if (oldText === newText) return {changed: false};
    if (!changes.length) return {code: 'invalid_changes', changed: false};
    const first = changes[0];
    view.focus();
    view.dispatch({changes: changes.map(change => ({
        from: from + change.from, to: from + change.to, insert: change.insert})),
        selection: {anchor: from + first.from,
            head: from + first.from + first.insert.length},
        scrollIntoView: true, userEvent: 'input'});
    return {changed: true, change_spans: changes.length,
        inserted_characters: changes.reduce((sum, change) => sum + change.insert.length, 0),
        deleted_characters: changes.reduce((sum, change) => sum + change.to - change.from, 0)};
}

function headings(text) {
    const results = [];
    const pattern = /\\(chapter|section|subsection|subsubsection)\*?\s*(?:\[[^\]]*\]\s*)?\{/g;
    const appendix = text.search(/\\appendix\b/);
    for (const match of text.matchAll(pattern)) {
        const lineStart = text.lastIndexOf('\n', match.index) + 1;
        if (text.slice(lineStart, match.index).includes('%')) continue;
        const from = match.index + match[0].length;
        let depth = 1, end = from;
        for (; end < text.length; end++) {
            if (text[end] === '\\') { end++; continue; }
            if (text[end] === '{') depth++;
            if (text[end] === '}' && --depth === 0) break;
        }
        if (depth !== 0) throw new Error('Unbalanced heading');
        results.push({command: match[1], title: text.slice(from, end), from, to: end,
            line: text.slice(0, match.index).split('\n').length,
            in_appendix: appendix >= 0 && match.index > appendix});
    }
    return results;
}
"""

FIND_HEADINGS = 'async () => {' + _HELPERS + """
    const {items, view, doc, text} = liveEditor();
    const hash = await textHash(text);
    if (view.state.doc !== doc) return {code: 'conflict'};
    return {document: items.get('editor.open_doc_name').value, hash,
        headings: headings(text).map(({from, to, ...heading}) => heading)};
}"""

REPLACE_HEADING = 'async (request) => {' + _HELPERS + r"""
    const {items, view, doc, text} = liveEditor();
    const hash = await textHash(text);
    if (hash !== request.expected_hash || view.state.doc !== doc
        || items.get('editor.view').value !== view
        || items.get('editor.open_doc_name').value !== request.document) {
        return {code: 'conflict', changed: false};
    }
    const targets = headings(text).filter(heading =>
        heading.line === request.line && heading.title === request.old_title);
    if (targets.length !== 1) return {code: 'target_not_found', changed: false};
    if (typeof request.new_title !== 'string' || !request.new_title.trim()
        || /[\\{}%$&#_^~\n\r]/.test(request.new_title)) {
        return {code: 'invalid_plain_title', changed: false};
    }
    if (!document.querySelector('button[aria-label="Reviewing"]')) {
        return {code: 'review_mode_required', changed: false};
    }
    const target = targets[0];
    if (request.new_title === target.title) return {changed: false};
    const result = dispatchMinimal(view, target.from, target.title,
        request.new_title, request.changes);
    if (!result.changed) return result;
    return {...result, document: request.document, line: target.line,
        old_title: target.title, new_title: request.new_title, sync_status: 'pending'};
}"""

FIND_TEXT = 'async (request) => {' + _HELPERS + """
    const {items, view, doc, text} = liveEditor();
    if (typeof request.text !== 'string' || !request.text.length) {
        return {code: 'invalid_search'};
    }
    const matches = [];
    for (let from = text.indexOf(request.text); from >= 0;
         from = text.indexOf(request.text, from + request.text.length)) {
        matches.push({line: doc.lineAt(from).number});
    }
    const hash = await textHash(text);
    if (view.state.doc !== doc) return {code: 'conflict'};
    return {document: items.get('editor.open_doc_name').value,
        hash, count: matches.length, matches: matches.slice(0, 20)};
}"""

REPLACE_TEXT = 'async (request) => {' + _HELPERS + r"""
    const {items, view, doc, text} = liveEditor();
    if (typeof request.old_text !== 'string' || !request.old_text.length
        || typeof request.new_text !== 'string') {
        return {code: 'invalid_replacement', changed: false};
    }
    const hash = await textHash(text);
    if (hash !== request.expected_hash || view.state.doc !== doc
        || items.get('editor.view').value !== view
        || items.get('editor.open_doc_name').value !== request.document) {
        return {code: 'conflict', changed: false};
    }
    const matches = [];
    for (let from = text.indexOf(request.old_text); from >= 0;
         from = text.indexOf(request.old_text, from + request.old_text.length)) {
        matches.push(from);
    }
    if (!matches.length) return {code: 'target_not_found', changed: false};
    let index = 0;
    if (request.nth == null) {
        if (matches.length !== 1) return {code: 'ambiguous_target', changed: false};
    } else {
        if (!Number.isInteger(request.nth) || request.nth < 1
            || request.nth > matches.length) {
            return {code: 'invalid_occurrence', changed: false};
        }
        index = request.nth - 1;
    }
    if (!document.querySelector('button[aria-label="Reviewing"]')) {
        return {code: 'review_mode_required', changed: false};
    }
    if (request.new_text === request.old_text) return {changed: false};
    const from = matches[index];
    const line = doc.lineAt(from).number;
    const result = dispatchMinimal(view, from, request.old_text,
        request.new_text, request.changes);
    if (!result.changed) return result;
    return {...result, document: request.document, line,
        sync_status: 'pending'};
}"""

READ_FILE = 'async (request) => {' + _HELPERS + """
    const {items, view, doc, text} = liveEditor();
    const path = items.get('editor.open_doc_name').value;
    if (request.document != null && request.document !== path) {
        return {code: 'document_not_open'};
    }
    const start = request.start_line ?? 1, end = request.end_line ?? start + 99;
    const budget = request.max_chars ?? 4000;
    if (!Number.isInteger(start) || start < 1 || start > doc.lines
        || !Number.isInteger(end) || end < start || !Number.isInteger(budget)
        || budget < 0 || budget > 65536) return {code: 'invalid_read_range'};
    const lines = text.split('\\n');
    const content = lines.slice(start - 1, Math.min(end, lines.length)).join('\\n');
    const characters = Array.from(content);
    const hash = await textHash(text);
    if (view.state.doc !== doc) return {code: 'conflict'};
    return {path, document: path, doc_id: items.get('editor.open_doc_id').value,
        hash, start_line: start, end_line: Math.min(end, lines.length),
        total_lines: lines.length, content: characters.slice(0, budget).join(''),
        truncated: characters.length > budget || end < lines.length};
}"""

GOTO_TEXT = 'async (request) => {' + _HELPERS + """
    const {view, doc, text} = liveEditor();
    if (typeof request.find !== 'string' || !request.find.length) {
        return {code: 'invalid_search'};
    }
    const nth = request.nth ?? 1, at = request.at ?? 'after';
    if (!Number.isInteger(nth) || nth < 1 || !['before', 'after'].includes(at)) {
        return {code: 'invalid_navigation'};
    }
    let from = -request.find.length;
    for (let index = 0; index < nth; index++) {
        from = text.indexOf(request.find, from + request.find.length);
        if (from < 0) return {code: 'target_not_found'};
    }
    const position = from + (at === 'after' ? request.find.length : 0);
    view.focus();
    view.dispatch({selection: {anchor: position}, scrollIntoView: true});
    return {line: doc.lineAt(position).number, position};
}"""
