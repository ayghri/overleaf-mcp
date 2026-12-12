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

The unit suite is offline and does not require an Overleaf session. Verify
live protocol changes against a disposable project as described in "Testing
live Overleaf behavior" below.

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

1. Every source mutation is a tracked suggestion. `_submit` always attaches a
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

## Pull request checklist

- [ ] The full offline unit suite (`pytest`) passes.
- [ ] Ruff lint checks pass.
- [ ] `git diff --check` reports no whitespace errors.
- [ ] New public behavior is documented.
- [ ] New or changed behavior has regression tests (and live protocol changes were checked against `MCPTest`).
- [ ] Reviewer safety and tracked-suggestion semantics are preserved.
- [ ] Tool metadata and default responses remain compact.
- [ ] Any live MCPTest suggestions were withdrawn.
