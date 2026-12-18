# Development Workflow

Use this workflow for each coding request.

## 1. Capture the request

Translate the request into a clear outcome:

```text
<my-request>
```

Identify:

- The user-visible behavior that must change.
- The affected entry points or channels.
- Important edge cases and existing behavior to preserve.

## 2. Scan relevant files

Search the repository before editing:

1. Find related symbols, routes, services, models, schemas, and tests.
2. Read the implementation and its direct callers.
3. Check database constraints, configuration, and existing patterns.
4. Inspect the current worktree so unrelated changes are not overwritten.

Focus on the smallest set of files needed to understand the request. Prefer
existing helpers and conventions over adding duplicate logic.

## 3. Make the change

Implement the smallest complete fix:

- Keep the change scoped to the request.
- Preserve type safety and existing behavior.
- Surface errors using the repository's existing error handling.
- Update directly related documentation when behavior changes.
- Do not revert or modify unrelated worktree changes.

## 4. Verify the implementation

Run the smallest useful validation:

```powershell
# Compile Python files
.\.venv\Scripts\python.exe -m compileall -q app

# Run focused automated tests
.\.venv\Scripts\python.exe -m pytest <relevant-test-file-or-selector>

# Check patch formatting
git --no-pager diff --check
```

If a focused test does not exist, create a small automated test for the new
behavior or run a minimal isolated verification using the project's configured
environment. Test both the requested behavior and the most important regression
case.

## 5. Report changed files

List only files changed for the request, with a short purpose for each:

```text
Changed files:
- app/path/to/file.py - Implements the requested behavior.
- tests/path/to/test_file.py - Covers the new behavior and regression case.
```

Call out unrelated pre-existing changes separately and leave them untouched.

## 6. Summarize the result

Finish with:

- What was changed.
- What was verified and whether it passed.
- Any limitations, follow-up work, or unrelated worktree changes.

Recommended format:

```text
Implemented:
- <behavior change>

Changed files:
- <file> - <purpose>

Verification:
- <command> - passed

Notes:
- <remaining limitation or unrelated change>
```
