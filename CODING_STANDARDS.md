# Fleet Gateway — Coding Standards

Applies to every model editing code under `fleet-gateway`. Read this before making any edit.

## Definition of done (per task)

- Only the files named in the task are edited; no unrelated files are touched.
- `uv run pytest` passes from `fleet-gateway`.
- `uv run ruff check src tests` passes from `fleet-gateway`.
- Every test named in the task exists and passes.
- No `pass`, `TODO`, or `FIXME` is left in changed code unless the task explicitly allows it.

## Affirmative rules (restated negatives)

- The audit decision word remains `allow` (never `allowed`).
- Skill marker grammar stays `<!-- skill:NAME -->` through `<!-- /skill -->`. Unclosed markers stay passthrough.
- Skill identifiers are not subject to hard-deny.
- Do not restore the listen-port-plus-100 deployment probe.
- Do not add a tokenizer.
- Work only under `fleet-gateway`. Do not edit `docs` unless a test name forces it.

## Verification checkpoint (after every edit)

1. Read the edited region back (at least 3 lines before and after).
2. Confirm indentation and syntax are valid.
3. Run the affected test or `uv run ruff check src tests`.
4. State which constraint from the plan is now satisfied.

## Stop condition

If you cannot determine the exact file, line, and symbol for the next change, stop and ask. Do not guess.
