# Contributing to Overleaf MCP

Thank you for improving Overleaf MCP. Changes should preserve reviewer safety,
live-edit correctness, and a small model-context footprint.

Canonical style reference:
[Google Python Style Guide](https://google.github.io/styleguide/pyguide.html).

## Development setup

Python 3.11 or newer is required. Poetry installs the package and development
tools declared in `pyproject.toml`:

```bash
git clone https://github.com/ayghri/overleaf-mcp.git
cd overleaf-mcp
poetry install --with dev
```

Run commands through Poetry so they use the project environment:

```bash
poetry run pytest
poetry run ruff check overleaf_mcp tests
```

Before submitting a change, rerun the complete checks:

```bash
poetry run ruff check overleaf_mcp tests
poetry run pytest
git diff --check
```

The unit suite is offline and does not require an Overleaf session.

## Python style

Follow the [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html)
with the project settings in `pyproject.toml` taking precedence. Ruff enforces
the configured lint rules and 100-character line limit.

- Use descriptive `snake_case` names for functions, methods, and variables;
  `PascalCase` for classes; and `UPPER_CASE` for constants.
- Put one imported module or symbol on each import line for clearer failure
  traces and simpler diffs. Multiple symbols on one line are permitted only for
  `typing` and `collections.abc`, matching the Google guide's exceptions.
- Add type annotations to public functions and to internal code where they make
  protocol or state boundaries clearer.
- Keep functions focused on one responsibility. Prefer small pure helpers for
  parsing, coordinate conversion, and operational-transform logic.
- Catch specific exceptions. Do not hide protocol or data-integrity failures
  behind a broad fallback.
- Write comments that explain why a constraint exists, not what the next line
  already says.
- Avoid adding a dependency when a small standard-library solution is clear and
  well tested.

Use Google-style docstrings for public modules, classes, functions, and methods.
A short function can use a one-line summary. A nontrivial function should
document its inputs, output, and raised errors:

```python
def utf16_index_to_py(text: str, offset: int) -> int:
    """Converts a ShareJS UTF-16 offset to a Python string index.

    Args:
        text: Unicode document text.
        offset: Zero-based UTF-16 code-unit offset.

    Returns:
        The corresponding Python code-point index.

    Raises:
        ValueError: If the offset exceeds the text or splits a surrogate pair.
    """
```

## Architectural invariants

Read `docs/ARCHITECTURE.md` before changing the transport or editor. In
particular, preserve these invariants:

1. Every source mutation is a tracked suggestion. `apply_op` always attaches a
   `meta.tc` identifier and never falls back to a direct edit.
2. Reviewer accounts cannot create project files. `create_file` only returns an
   owner-action request that the agent relays to the user.
3. WebSocket frames are decoded from raw bytes as strict UTF-8. The legacy
   Socket.IO application-string codec is applied once after JSON parsing.
   Internal editor offsets use Python code-point indices; only the ShareJS
   boundary converts to or from JavaScript UTF-16 code units.
4. Edits are anchored to document content. Prefer `goto_text` and selection
   operations over absolute line numbers.
5. Context is a resource. Tool descriptions must stay short, reads and searches
   must be bounded, and binary data should be returned as local artifact paths.
6. Shared workflow guidance belongs in `workflow_help`. Do not add global
   MCP server instructions because some MCP hosts repeat them for every tool.

## Adding or changing an MCP tool

1. Put reusable behavior in `client.py`, `editor.py`, or another focused module.
   Keep the decorated function in `server.py` thin.
2. Give the tool a one- or two-sentence docstring describing only its local
   behavior, important safety semantics, and non-obvious parameters.
3. Return compact structured data by default. Put expensive metadata behind a
   `detail` flag and include a continuation cursor whenever output is truncated.
4. Add offline tests for success, boundary cases, and failure behavior.
5. Confirm that `server_info` exposes the new tool and that the total schema has
   not grown unexpectedly.

## Testing live Overleaf behavior

Use a disposable project such as `MCPTest` for manual integration tests. Never
run mutation probes on a paper or another user project.

- Use a unique agent id.
- Confirm the test document has no pending changes before editing it.
- Put cleanup in a `finally` block and withdraw every test suggestion.
- Verify the document content and `list_changes` after cleanup.
- Do not accept or reject suggestions programmatically.
- Do not print authentication cookies, document bodies, or project identifiers
  in logs or issue reports.

Transport changes should test ASCII, accented text, smart punctuation, CJK, and
the explicit rejection of astral insertion text such as emoji. OT tests should
cover compound insert/delete operations and invalid UTF-16 boundaries.

### Browser integration probes

After `overleaf-mcp-login`, run the read-only probe from the repository root:

```bash
python scripts/probe_browser.py
```

It opens only the project named `MCPTest`, waits for its application-owned
CodeMirror view and Reviewing control, and reads the live document model five
times. Output contains hashes, sizes, timings, and API capabilities; it omits
document bodies and project/account identifiers. Playwright and Chromium must
be installed as described in the README.

To test a real tracked insertion and its withdrawal:

```bash
python scripts/probe_browser_edit.py
```

This probe refuses a document with pending suggestions. It opens a second browser
context with the same saved account, verifies exact cursor-position delivery,
inserts a unique LaTeX comment through the real editor, and verifies a persisted
suggestion and the second browser's live text update. A stale-hash mutation in
that second browser must fail. Cleanup reverses only the unique insertion and
checks the original text hash and zero pending suggestions. It never accepts or
rejects suggestions. If interrupted, inspect `MCPTest` before rerunning; do not
remove unrelated changes to make the guard pass.

Validated in `MCPTest`: warm model reads took 0.43–0.65 ms with no page requests
in one five-read sample; browser/project startup took about 2 seconds. A tracked
local transaction returned in about 12 ms. These are exploratory local timings,
not end-to-end save latency or performance guarantees. Independent `/ranges`
reads verify persistence in the test only; they are not the proposed production
read path. A transport acknowledgement alone is not proof of saving.

These probes validate the active document and collaboration events. Background
models for other files, production save/error notifications, recovery, and
visual presence from a different account still require integration work. The
MCP's existing editing backend is unchanged by the probes.

For a manual presence check, `python scripts/live_browser_presence.py` keeps one
browser connected until its stdin receives `{"action":"quit"}` or closes. Its
lock rejects a second instance before browser launch. Reuse the running session;
if a restart is necessary, close the old browser first. The automated edit probe
uses an observer solely for integration assertions; do not run it alongside a
manual presence check. The live harness also supports `find_headings` and
hash-guarded `replace_heading`; requested edits remain pending for owner review.

The same process exposes a local control API. Use normal Python from the repo
checkout, without importing Playwright or installing an MCP client SDK:

```python
from overleaf_mcp.control import Client

client = Client()
print(client.call("status"))
snapshot = client.read_file("main.tex", start_line=70, end_line=80)
result = client.replace_text(
    "main.tex",
    old_text="This is the first line of the intro section.",
    new_text="This is the first line of the introduction section.",
    expected_hash=snapshot["hash"],
)
```

`Client` uses only standard-library modules and works with `python -S`. It
discovers the running process through the private endpoint file under the state
directory; it does not launch a browser. `client.call(method, **params)` also
supports `find_text`, `goto_text`, `move`, `find_headings`, `list_changes`, and
`shutdown`. `status` lists available methods. Read/search commands use the live
model; `list_changes` explicitly fetches persisted review metadata for checking.
Edits return `pending` immediately and never imply confirmed saving.

All API/stdin replacements compute minimal character changes before submitting
one editor transaction. The example inserts only `duction`. A failed hash or
ambiguous match refuses the edit; transport failure never automatically retries
a mutation. These commands share the live harness's browser handler. Integrating
that handler with the production MCP tool adapters remains part of `TASK.md`.

## Pull request checklist

- [ ] The full unit suite passes.
- [ ] Ruff lint checks pass.
- [ ] `git diff --check` reports no whitespace errors.
- [ ] New public behavior is documented.
- [ ] New or changed behavior has regression tests.
- [ ] Reviewer safety and tracked-suggestion semantics are preserved.
- [ ] Tool metadata and default responses remain compact.
- [ ] Any live MCPTest suggestions were withdrawn.
