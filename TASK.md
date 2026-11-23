# Persistent browser-backed MCP server

## Goal and baseline

Make Overleaf interactions fast by keeping the real editor open in a headless
browser, with live document state available between tool calls. Collaborators
must see the agent online, its active document, cursor, selections, and tracked
suggestions.

Baseline: branch `daemon`, commit `a54e254`. The current stdio server already
keeps HTTP/Socket.IO connections and document caches alive, and broadcasts its
own cursor positions. Playwright currently serves only the headed login. Replace
that custom editing/presence backend with Overleaf's actual browser editor.

Browser integration is now prototyped in `MCPTest` (see the reproducible scripts
and results in `docs/CONTRIBUTING.md`). The main editor is available through
`window.overleaf.unstable.store.items.get('editor.view').value`. Wait for that
view to be connected and the Reviewing control to be ready; an arbitrary
`.cm-content` may be a transient editor or a comment composer. Read its immutable
`state.doc`; normal `view.dispatch` transactions and selections already publish
through Overleaf's browser collaboration connection. This is an unstable
application interface: isolate it in the adapter and fail if it disappears.

## Architecture and lifecycle

- Keep one `overleaf-mcp` stdio process per application/agent. The application
  starts it using the existing MCP command and reuses it for subsequent calls.
  This long-running server is the background worker; no separate daemon service,
  proxy, or daemon CLI is required.
- Expose a local control API in that same process for direct scripting. Its
  Python client must use only the standard library and connect to the existing
  browser, never start another one. Authenticate a loopback-only listener via
  an owner-only endpoint file. API, stdin, and MCP adapters must share backend
  handlers, including reads, literal search, cursor navigation, and replacement;
  individual edits must not require code changes or server restarts. Never
  automatically replay a mutation after a lost connection.
- One bot identity must have exactly one active collaborator connection in a
  project. Enforce single ownership before connecting; concurrent duplicate
  starts fail without opening another browser. Recovery or deployment must close
  the old connection before opening its replacement, with no overlapping
  handoff. Normal operation must never launch an observer session.
- The server owns one persistent headless Chromium process and authenticated
  context through Playwright's async API. Load the existing saved login state.
  Open and warm the configured project during startup; otherwise attach on
  `select_project`. Keep a working editor page per visited project until shutdown
  and reuse it when switching back. First access may need network setup.
- Preserve `--agent-id`, `--project`, `--auth-file`, `--list-agents`, unique live
  agent ids, per-agent saved project selection, XDG paths, and `OVERLEAF_*`
  overrides. Preserve resolution precedence: flag > environment > agent config
  > global config > default, with saved selection as the unconfigured fallback.
- Each server owns its project selection, cursor, inbox delivery state, compile
  cache, and artifacts. Applications have independent browser sessions; they
  collaborate through Overleaf. An `agent_id` is a local identity, not a promise
  to change the signed-in account's displayed name.
- On stdio closure, termination, or startup failure, close owned pages/browser,
  cancel tasks, and release the registry entry. The browser lives as long as
  its MCP server, not across application shutdowns. Recover crashed pages/browser
  on the next call using saved auth; never replay mutations automatically.
- Keep `overleaf-mcp-login` as the headed authentication flow. Expired auth
  produces a rerun-login hint; reload refreshed credentials without requiring
  the application to restart.

## Browser behavior and fast path

- Use the loaded Overleaf editor's normal UI or editor transaction/selection
  APIs for source edits, navigation, and presence. Overleaf's own browser
  collaboration connection must publish them. Merely opening a browser while
  continuing custom raw Socket.IO editing does not satisfy this task.
- Explicit navigation focuses the target document and positions the real caret
  or selection. Edits expose their working location. Pages remain connected
  between calls, including idle intervals. Background inspection must not yank
  the working cursor or selection.
- Encapsulate browser integration in an adapter. Observe document/tree/review
  events and maintain synchronized text snapshots, hashes, and metadata. Subscribe
  through the loaded application's browser integration; load documents once as
  needed and reuse their live models. Search, bounded reads, and inbox waits
  should consume this state without fetching endpoints on every tool call.
- Use event-driven readiness/change/save notifications. Do not reload pages,
  resubscribe documents, perform blanket network-idle waits, or use fixed sleeps
  for each command. Cache hashes until text changes. Keep Playwright and MCP
  dispatch asynchronous; move blocking PDF/rendering work off the event loop.
- Serialize operations affecting the working page and document, while allowing
  background events and unrelated reads to proceed. Capture project/document
  identity when dispatching so a project switch cannot redirect an in-flight edit.
- Browser collaboration still needs network traffic. Warm reads and navigation
  should not wait for an extra server fetch; compilation, first-time loading,
  downloads, reconnection, and confirmation of saving may require a response.
  Supplemental HTTP remains allowed for discovery, compile outputs, and binaries.
- An edit may return immediately after applying a tracked editor transaction,
  with `sync_status: "pending"`. Return `"saved"` only after browser save
  confirmation. Add `get_sync_status(path=None)` to inspect cached pending/saved/
  error state without forcing a fetch; surface background save failures on later
  calls. Never label a local editor update as confirmed persistence. If failure
  leaves application/persistence uncertain, report `outcome_unknown` and require
  inspection before retrying.

## Snapshots and safe mutations

- Every text `read_file` response adds `hash` and `doc_id` to its existing content,
  version, and pagination fields. Hash the **entire document** as lowercase
  SHA-256 of exact decoded lines joined with `\n`, encoded as UTF-8; do not trim,
  normalize Unicode, or hash only a slice. Content and metadata come from one
  live snapshot and include `sync_status` so unsaved local text is identifiable.
  Binary metadata has no text hash. Restart multi-page reads if
  identity/hash changes. Keep browser version metadata where available; never
  present a local snapshot revision as a confirmed server revision.
- Require `expected_hash` on `insert_at_cursor`, `delete_selection`,
  `delete_line_offset`, `replace_line_offset`, `edit_file`, `undo_change`,
  `revise_change`, `claim_command`, and `complete_command`. No missing-hash,
  force, or unchecked legacy route. Navigation/selection and `list_changes`
  return document identity/hash; inbox results include them per task.
- Add `replace_text(path, old_text, new_text, expected_hash, nth=None)` for exact
  replacement. Nonempty `old_text` is literal; omitted `nth` requires exactly one
  match, while a positive 1-based `nth` selects a non-overlapping match counted
  left to right. Empty `new_text` deletes. Missing, ambiguous, and out-of-range
  targets fail without editing. Apply replacement as one tracked transaction.
- Compute a character-level diff inside every replacement, including headings
  and cursor selection replacements. Send only changed spans in one editor
  transaction, using original-document UTF-16 coordinates; preserve equal spans.
  For `intro` → `introduction`, the suggestion must insert only `duction`, with
  no deletion or re-insertion of the surrounding sentence. Reuse the pure diff
  helpers; do not trust client-supplied patches to bypass this behavior.
- Under a document's local mutation gate, validate synchronized browser state,
  compare the hash, resolve/verify the target, and apply the transaction. Perform
  validation and application together inside the browser to avoid an extra
  Python/browser round trip between them. Update local snapshots before allowing
  the next local writer. Multi-span diffs must validate between transactions and
  report partial/unknown outcomes if interrupted.
- A mismatch returns structured `code: "conflict"`, `path`, `doc_id`,
  `expected_hash`, `current_hash`, and a reread hint, with zero edits. Missing
  documents, invalid targets, and unavailable synchronization have distinct
  errors. Never silently refresh the hash and retry. Successful edits return
  post-transaction identity/hash and save status; a valid no-op is `changed: false`.
- Preserve content anchors, forward-selection guards, whole-file minimal diffs,
  suggestion ownership/live-id checks, `expect_chars`, and inbox marker checks.
  Invalidate cursors when their document is deleted/recreated or their position
  cannot be recovered. On disconnection or missed updates, mark state unusable
  until resynchronized rather than serving it as current.

Hashes reject stale content already observed by the browser, including other
agents' edits. Separate application servers have no shared mutation coordinator:
local validation cannot guarantee atomic compare-and-swap against simultaneous
edits in another browser. Preserve normal Overleaf collaboration handling and
state this limit. Cross-process locking or a shared service is outside scope.

## Preserve the existing tool contract

Keep all 33 existing tools and bounded/default responses, except for the explicit
hash parameters and additive fields above:

- Projects: `list_projects`, `current_project`, `select_project`,
  `accept_project_invite`, including pending invitation validation.
- Inspection: `list_files`, `create_file`, `read_file`, `search`, `download_file`,
  `list_changes`, `list_comments`; preserve slicing, pagination, filters, anchors,
  and download limits. `create_file` still requests owner action only.
- Editing: `goto_file`, `goto_text`, `select_to_text`, and all mutations listed
  above; preserve each tool's purpose and compact suggestion metadata.
- Inbox: `whoami`, `get_commands`, `wait_for_command`, `claim_command`,
  `complete_command`; retain named-agent routing and event-driven 1–120s waits.
- Outputs: `compile_project`, `get_logs`, `get_page_count`, `screenshot`; preserve
  draft/clean/detail options and MCP images or paths as requested. Scope caches
  and artifact paths to agent/project/build/request. PyMuPDF may remain in use.
- Help: `workflow_help`, `server_info`, `report_issue`; document the browser/hash/
  pending-save workflow once in help, expose browser health in server info, and
  keep issue preparation free of submission or sensitive diagnostics.

All source mutations, including inbox markers and suggestion management, must
use the browser's tracked-change workflow. Verify review mode before edits and
after reconnect/navigation; fail without writing when unavailable, regardless
of account permissions. Never accept/reject suggestions or fall back to direct
editing. Preserve Unicode/index correctness across Python and browser APIs;
retain non-BMP insertion rejection until the browser path is validated.

## Acceptance and deliverables

- Offline tests with a fake browser adapter verify one browser launch per server,
  page/model reuse, independent application instances, registry cleanup, project
  switching, nonblocking waits, save states/failures, auth expiry, and recovery.
- Instrument the warm path: repeated reads/searches/navigation must not cause
  document fetches, page reloads, or browser launches. Record cold-start and warm
  operation latency separately; avoid flaky timing thresholds in unit tests.
- Test snapshot/hash consistency, Unicode/newlines, stale edits with zero writes,
  exact replacement matching, every legacy mutation's preconditions, tracked-only
  writes, cursor invalidation, and interrupted multi-span changes. Cover an edit
  from a second browser reaching the first before its stale write is attempted.
- Test direct clients with site-packages disabled, authentication, shared browser
  ownership across repeated calls, concurrent reads, bounded messages, and
  unknown mutation outcomes without replay. Assert exact changed spans for the
  introduction example and for multiple edits separated by unchanged text.
- Browser integration checks cover actual focus/selection, document events,
  tracked transactions, and save confirmation. In a disposable live project, a
  second collaborator must see persistent presence, file/cursor/selection changes,
  and pending suggestions. Withdraw all test suggestions afterward.
- Update README, architecture, packaging, and Docker instructions for one stdio
  server with browser runtime dependencies and the new hash/save workflow.
  Playwright/Chromium are runtime requirements. Run the full offline suite,
  Ruff, and `git diff --check`. Do not add a shared daemon, custom transport,
  service installer, or automatic conflict resolution.
